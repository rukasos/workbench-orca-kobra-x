# /// script
# requires-python = ">=3.12"
# dependencies = ["paho-mqtt>=2.0.0"]
# RSA (the MQTT password and Agora's key wrap) is implemented on top of the
# standard library, so nothing compiled is installed or loaded at runtime.
#
# [tool.orcaslicer.plugin]
# name = "Anycubic Cloud Workbench"
# description = "Bancada Anycubic Cloud para Kobra X no OrcaSlicer: câmera ao vivo, miniatura 3D, 4 filamentos, controle térmico/velocidade/eixos e ponte remota."
# author = "Anycubic Cloud Print Contributors"
# version = "1.6.14"
# ///
"""
Anycubic Cloud plugin for OrcaSlicer.

Provides:
  * A "Anycubic Cloud" main-window page (Pages capability) showing live printer
    status polled from the cloud MQTT broker.
  * Script capabilities (Plugins dialog -> Run):
      - "Anycubic Login"     : paste the RS256 access token, exchange it for a
                               workbench token, cache it locally.
      - "Select Printer"     : pick the Anycubic printer to monitor. Monitoring
                                starts automatically when a printer is selected.
  * A custom Config tab (login form) via has_config_ui()/get_config_ui().
  * A "Print from folder" panel on the dashboard: lists G-code from a watched
    folder, uploads it to Anycubic Cloud, and (after explicit confirmation)
    starts the print with order 1 on the selected printer. Folder scanning runs
    on a background watcher; the dashboard only reads its cached snapshot.
  * A "Camera" panel on the dashboard: opens the printer's cloud camera with
    order 1001 and plays its WebRTC feed. Newer firmware publishes through
    Agora ("shengwang"), older firmware through AWS Kinesis Video Streams; both
    are handled. Stop closes the stream with MQTT stopCapture (KVS only) and
    order 1002. The camera is monitoring-only; it never touches an active
    print.

Protocol details (verified):
  HTTP  : XX-Signature = MD5(KEY_A + ts + XX-Version + KEY_B + nonce + KEY_A)
  Login : POST /v3/public/loginWithAccessToken  {device_type, access_token, pc_id}
  MQTT  : clientId = pcf_md5(token)
          username = user|pcf|email|md5("pcf_"+md5(token)+password+"pcf_"+md5(token))
          password = base64(RSA_PKCS1v15(broker_pub, token))
          subscribe anycubic/anycubicCloud/v1/+/public/{machine_type}/{unionid}/#
  Upload: lockStorageSpace -> PUT preSignUrl -> profile/newUploadFile -> unlock
  Print : POST /work/operation/sendOrder {order_id:1, ...}
  Control: POST /work/operation/sendOrder {order_id:2|3|4, printer_id, project_id, ...}
  Camera : POST /work/operation/sendOrder {order_id:"1001", printer_id,
           shengwang_rtc_support:true} -> data.shengwang (Agora) or data.token
           (legacy AWS STS). Agora needs no MQTT command; KVS needs
           MQTT video/startCapture and plays a SigV4-presigned WSS URL.
           POST /work/operation/sendOrder {order_id:1002} closes the session.

Control commands are limited to the explicitly confirmed "Upload + start print"
and the confirmed Pause/Resume/Stop buttons on the dashboard. Every command is
re-checked against the cloud's active project immediately before it is sent,
so a stale dashboard cannot act on a job that has already finished. The camera
is strictly a viewer: its only printer-side messages are the legacy KVS
startCapture and stopCapture.
"""

import base64
import hashlib
import hmac
import io
import json
import os
import queue
import re
import socketserver
import ssl
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import orca


# ============================================================================
# Constants (verified from reverse engineering)
# ============================================================================

KEY_A = "f9b3528877c94d5c9c5af32245db46ef"
KEY_B = "0cf75926606049a3937f56b0373b99fb"
XX_VERSION = "2.0.0.3"
CLOUD_BASE = "https://cloud-universe.anycubic.com"
GATEWAY_PREFIX = "/p/p/workbench/api"
DEVICE_TYPE = "pcf"
IS_CN = "0"
LANGUAGE = "US"

MQTT_HOST = "mqtt-universe.anycubic.com"
MQTT_PORT = 8883
MQTT_SUB_TEMPLATE = "anycubic/anycubicCloud/v1/+/public/{machine_type}/{unionid}/#"
MQTT_VIDEO_TEMPLATE = "anycubic/anycubicCloud/v1/web/printer/{machine_type}/{unionid}/video"
MQTT_SKIP_TEMPLATE = "anycubic/anycubicCloud/v1/web/printer/{machine_type}/{unionid}/skip"
# paho-mqtt passes source_address=("", 0) to socket.create_connection even when
# no bind address is configured, so the host's audit hook sees socket.bind.
# A first connect can be blocked while the permission prompt is open; retry
# until the user approves instead of giving up permanently.
MQTT_CONNECT_RETRY_MIN = 2.0
MQTT_CONNECT_RETRY_MAX = 30.0

LOGIN_PATH = "/v3/public/loginWithAccessToken"
PRINTERS_PATH = "/work/printer/getPrinters"
UPLOAD_LOCK_PATH = "/v2/cloud_storage/lockStorageSpace"
UPLOAD_UNLOCK_PATH = "/v2/cloud_storage/unlockStorageSpace"
UPLOAD_CLAIM_PATH = "/v2/profile/newUploadFile"
SEND_ORDER_PATH = "/work/operation/sendOrder"
GCODE_INFO_PATH = "/work/gcode/info"
SKIP_OBJECTS_ORDER_ID = 1238
PROJECTS_PATH = "/work/project/getProjects"
USER_FILES_PATH = "/work/index/files"
DELETE_CLOUD_FILES_PATH = "/work/index/delFiles"
USER_STORE_PATH = "/work/index/getUserStore"

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
TLS_DIR = os.path.join(PLUGIN_DIR, "tls")
_resolved_storage_dir = None


def _get_data_dir():
    """Lazily resolve OrcaSlicer's persistent plugin storage dir once available.
    Never performs out-of-sandbox writes at module import time.
    """
    global _resolved_storage_dir
    if _resolved_storage_dir:
        return _resolved_storage_dir
    try:
        storage_fn = getattr(getattr(getattr(orca, "host", None), "plugin", None), "storage", None)
        if callable(storage_fn):
            d = storage_fn()
            if d and isinstance(d, str):
                os.makedirs(d, exist_ok=True)
                for fname in ("state.json", "wb_prefs.json", "wb_thumbs.json"):
                    dst = os.path.join(d, fname)
                    src = os.path.join(PLUGIN_DIR, fname)
                    if not os.path.exists(dst) and os.path.isfile(src):
                        try:
                            import shutil
                            shutil.copy2(src, dst)
                        except Exception:
                            pass
                _resolved_storage_dir = d
                return d
    except Exception:
        pass
    return PLUGIN_DIR


def _state_path():
    return os.path.join(_get_data_dir(), "state.json")


STATE_PATH = os.path.join(PLUGIN_DIR, "state.json")
CA_PATH = os.path.join(TLS_DIR, "ca.pem")
BROKER_PUB_PATH = os.path.join(TLS_DIR, "broker_pub.pem")

# The Orca plugin hub installs a single .py or .whl file, so a sibling tls/
# directory will not exist for hub-installed copies. Keep the PEMs embedded as
# the always-available fallback; the files above remain an override for local
# development.
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIECDCCAvCgAwIBAgIBATANBgkqhkiG9w0BAQsFADCBmzELMAkGA1UEBhMCQ04x
EjAQBgNVBAgMCUd1YW5nZG9uZzERMA8GA1UEBwwIU2hlbnpoZW4xETAPBgNVBAoM
CEFueWN1YmljMREwDwYDVQQLDAhBbnljdWJpYzETMBEGA1UEAwwKQUMgUm9vdCBD
QTEqMCgGCSqGSIb3DQEJARYbYW55Y3ViaWNfY2xvdWRAYW55Y3ViaWMuY29tMCAX
DTIzMDcxMjA2NDgwNVoYDzIxMjMwNzEzMDY0ODA1WjCBmzELMAkGA1UEBhMCQ04x
EjAQBgNVBAgMCUd1YW5nZG9uZzERMA8GA1UEBwwIU2hlbnpoZW4xETAPBgNVBAoM
CEFueWN1YmljMREwDwYDVQQLDAhBbnljdWJpYzETMBEGA1UEAwwKQUMgUm9vdCBD
QTEqMCgGCSqGSIb3DQEJARYbYW55Y3ViaWNfY2xvdWRAYW55Y3ViaWMuY29tMIIB
IjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAn2Kpx1AzT2Df1kf1MImTdqCg
q5JDGdFTMw/Mx4TN6+oYUQyVUcSs8j+EPFlaCja7t9nXoNLrfS26PwdDzJEt+wVD
CdoWvNxuie+0w2Zk8lpRHn76z+waTONO3OLaneWe0xINNMtAqmuV0w2HSoNmvrLq
J7iO8moNeUO92fHUAnwkrNCtKeWpB80DLdVJBZRUeiL7KKH+7ud343KcfWLpC5cj
9RyZYVCEShwY9/tPN40Jg+jk43JiFbu5ruAMPuUWn5Iy/6ENnyBKk21uYxED3y/O
KNVJyl8+fZMgZriCzIP2YsU52O7nbr2iWytA1a1ZTIyiUPpGYQSYY8PSV7vwxwID
AQABo1MwUTAdBgNVHQ4EFgQUJZA6qRREX697ta0fYDWzSrYKxyIwHwYDVR0jBBgw
FoAUJZA6qRREX697ta0fYDWzSrYKxyIwDwYDVR0TAQH/BAUwAwEB/zANBgkqhkiG
9w0BAQsFAAOCAQEALPq1pVM6KjsJJx2Dk12JEN3AdYjj6oBKTBOYm1GvuuY+zN/a
ZTCuNADJQHg/UUypx5ZygJudIkDcLLmYPv99C+kNacbPIl6BqUQUEo4qNuxHqvCT
d48HMO6dngGY98pjBzHfHUH25LLAb0I/BqIx++XgZK/u7hea7xOkcBi11gpSplnj
Bzf3h7gl9iGr+FEAWmZAKVyNXZ9tMsf5AEJVgfaDG6UXyPKeMhO6zVC58quArL5r
LXVIJknBKbtnQ9n3qqExNyBWsvkQxgD+o07rZzdehnExZ5+LjeF6ktyP0e7BgFqW
mqBFWhzKUShFFw+6tjt9piDil2agec2b2JEEuA==
-----END CERTIFICATE-----
"""

BROKER_PUB_PEM = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAn2Kpx1AzT2Df1kf1MImT
dqCgq5JDGdFTMw/Mx4TN6+oYUQyVUcSs8j+EPFlaCja7t9nXoNLrfS26PwdDzJEt
+wVDCdoWvNxuie+0w2Zk8lpRHn76z+waTONO3OLaneWe0xINNMtAqmuV0w2HSoNm
vrLqJ7iO8moNeUO92fHUAnwkrNCtKeWpB80DLdVJBZRUeiL7KKH+7ud343KcfWLp
C5cj9RyZYVCEShwY9/tPN40Jg+jk43JiFbu5ruAMPuUWn5Iy/6ENnyBKk21uYxED
3y/OKNVJyl8+fZMgZriCzIP2YsU52O7nbr2iWytA1a1ZTIyiUPpGYQSYY8PSV7vw
xwIDAQAB
-----END PUBLIC KEY-----
"""

PLUGIN_VERSION = "1.6.14"

# Auto-updater: checks the dedicated public plugin repo on startup (and on
# manual request) so friends/other PCs receive new versions automatically
# without touching state.json or wb_prefs.json.
UPDATE_REPO = "rukasos/workbench-orca-kobra-x"
UPDATE_BRANCH = "main"
UPDATE_MANIFEST_URL = (
    f"https://raw.githubusercontent.com/{UPDATE_REPO}/{UPDATE_BRANCH}/version.json"
)
UPDATE_SCRIPT_URL = (
    f"https://raw.githubusercontent.com/{UPDATE_REPO}/{UPDATE_BRANCH}/anycubic_cloud_workbench.py"
)
UPDATE_CHECK_INTERVAL = 6 * 3600  # 6 hours between automatic checks
UPDATE_HTTP_TIMEOUT = 12

_update_lock = threading.Lock()
_update_state = {
    "current_version": PLUGIN_VERSION,
    "latest_version": PLUGIN_VERSION,
    "status": "idle",        # idle | checking | up_to_date | updated | error
    "message": "",
    "notes": "",
    "last_check_ts": 0.0,
    "restart_required": False,
}


def _parse_version(ver: str) -> tuple:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(n) for n in nums) if nums else (0,)


def updater_status() -> dict:
    with _update_lock:
        return dict(_update_state)


def _fetch_raw_bytes(url: str, timeout: int = UPDATE_HTTP_TIMEOUT) -> bytes:
    from urllib import request as urlrequest
    sep = "&" if "?" in url else "?"
    bust_url = f"{url}{sep}t={int(time.time())}"
    req = urlrequest.Request(
        bust_url,
        headers={
            "User-Agent": f"AnycubicCloudWorkbench/{PLUGIN_VERSION}",
            "Cache-Control": "no-cache",
        },
    )
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _check_and_apply_update(manual: bool = False, on_done=None):
    with _update_lock:
        if _update_state["status"] == "checking":
            return
        if _update_state["restart_required"] and not manual:
            return
        now = time.time()
        if not manual and _update_state["last_check_ts"] and (now - _update_state["last_check_ts"]) < UPDATE_CHECK_INTERVAL:
            return
        _update_state["status"] = "checking"
        _update_state["message"] = "Verificando atualizações..."
    if on_done:
        try:
            on_done()
        except Exception:
            pass

    try:
        manifest_raw = _fetch_raw_bytes(UPDATE_MANIFEST_URL)
        manifest = json.loads(manifest_raw.decode("utf-8"))
        remote_ver = str(manifest.get("version") or "").strip()
        expected_sha = str(manifest.get("sha256") or "").strip().lower()
        notes = str(manifest.get("notes") or "").strip()
        if not remote_ver:
            raise ValueError("Manifesto de versão inválido.")

        if _parse_version(remote_ver) <= _parse_version(PLUGIN_VERSION):
            with _update_lock:
                _update_state["latest_version"] = remote_ver
                _update_state["status"] = "up_to_date"
                _update_state["message"] = f"Atualizado (v{PLUGIN_VERSION})"
                _update_state["notes"] = notes
                _update_state["last_check_ts"] = time.time()
            if manual:
                STATE.set_notice(f"Workbench já está na versão mais recente (v{PLUGIN_VERSION}).")
            return

        script_url = str(manifest.get("script_url") or UPDATE_SCRIPT_URL).strip()
        if not script_url.startswith("https://raw.githubusercontent.com/"):
            script_url = UPDATE_SCRIPT_URL
        script_bytes = _fetch_raw_bytes(script_url, timeout=30)
        if len(script_bytes) < 50000:
            raise ValueError("Arquivo baixado parece incompleto.")

        actual_sha = hashlib.sha256(script_bytes).hexdigest().lower()
        if expected_sha and actual_sha != expected_sha:
            raise ValueError("Falha na verificação SHA-256 da atualização.")

        code_text = script_bytes.decode("utf-8")
        if "PLUGIN_VERSION" not in code_text or "AnycubicCloudPlugin" not in code_text:
            raise ValueError("Conteúdo baixado não é um plugin válido.")

        # Validate Python syntax in-memory before touching the installed file
        compile(code_text, "anycubic_cloud_workbench.py", "exec")

        target_path = os.path.abspath(__file__)
        tmp_path = target_path + ".update.tmp"
        bak_path = target_path + ".bak"
        with open(tmp_path, "wb") as f:
            f.write(script_bytes)
        try:
            with open(target_path, "rb") as src, open(bak_path, "wb") as dst:
                dst.write(src.read())
        except Exception:
            pass
        os.replace(tmp_path, target_path)

        with _update_lock:
            _update_state["latest_version"] = remote_ver
            _update_state["status"] = "updated"
            _update_state["message"] = f"Atualizado para v{remote_ver}! Reinicie o OrcaSlicer."
            _update_state["notes"] = notes
            _update_state["last_check_ts"] = time.time()
            _update_state["restart_required"] = True

        STATE.set_notice(
            f"Workbench atualizado automaticamente para v{remote_ver}! Reinicie o OrcaSlicer para ativar."
        )
    except Exception as exc:
        err_msg = str(exc)
        with _update_lock:
            _update_state["status"] = "error" if manual else "idle"
            _update_state["message"] = f"Erro ao verificar atualização: {err_msg}" if manual else ""
            _update_state["last_check_ts"] = time.time()
        if manual:
            STATE.set_notice(f"Não foi possível verificar atualização: {err_msg}", error=True)
    finally:
        if on_done:
            try:
                on_done()
            except Exception:
                pass


def check_for_updates_async(manual: bool = False, delay: float = 0.0, on_done=None):
    def _runner():
        if delay > 0:
            time.sleep(delay)
        _check_and_apply_update(manual=manual, on_done=on_done)
    threading.Thread(
        target=_runner,
        name="anycubic-auto-updater",
        daemon=True,
    ).start()

# Local OctoPrint-compatible bridge. OrcaSlicer's Physical Printer "Octo/Klipper"
# host type uploads to this loopback server, which forwards the file to Anycubic
# Cloud and (when print=true) starts it on the selected printer. The port is
# fixed so the OrcaSlicer printer preset only has to be configured once; the
# socket grant in register_capabilities() matches this exact address.
BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 5766
BRIDGE_MAX_UPLOAD = 1024 * 1024 * 1024
BRIDGE_RETRY_SECONDS = 10.0

# G-code files are read from a local folder. The host grants file-read access
# per directory tree, so keep the allowed roots to the usual export folders.
WATCH_ROOTS = tuple(
    os.path.realpath(os.path.expanduser(path))
    for path in ("~/Downloads", "~/Desktop", "~/Documents")
)
DEFAULT_WATCH_DIR = os.path.join(os.path.expanduser("~"), "Downloads")
# Orca documents a "<folder>/*" grant as covering the folder itself, but its
# audit hook blocks a scan of the root unless the exact path is granted too.
# Request both so listing ~/Downloads is allowed.
WATCH_PERMISSIONS = []
for _root in WATCH_ROOTS:
    WATCH_PERMISSIONS.extend([_root, os.path.join(_root, "*")])
WATCH_EXTENSIONS = (".gcode", ".gco")
WATCH_FILE_LIMIT = 40
WATCH_CACHE_SECONDS = 5.0

# v0.6.1: directory enumeration can block indefinitely on macOS (TCC / file
# provider / iCloud). It must therefore never run on the UI thread. A single
# daemon watcher owns all filesystem access and publishes a cached snapshot;
# build_status() only copies that snapshot. Set WATCH_BACKGROUND = False in
# tests to use the old synchronous scanner.
WATCH_BACKGROUND = False
WATCH_SCAN_INTERVAL = 5.0
WATCH_STALL_SECONDS = 20.0

START_PRINT_RETRIES = 3
START_PRINT_RETRY_DELAY = 3.0

# status/report is published on change plus roughly every 5 minutes.
STATUS_INTERVAL = 300.0
STALE_AFTER = 2 * STATUS_INTERVAL

# Printer states that mean "do not start another job".
BUSY_STATES = {
    "printing", "working", "busy", "paused", "pausing", "resuming",
    "heating", "preheating", "leveling", "preparing", "starting", "calibrating",
    "downloading", "checking", "slicing",
    "filament_change", "change_filament", "changing_filament", "changing",
    "color_change", "material_change", "feeding", "retracting", "flushing",
    "purging", "cutting", "loading", "unloading", "wiping", "cleaning",
    "switching", "extruding", "auto_leveling", "vibration",
}
BUSY_STATE_SUBSTRINGS = (
    "print", "work", "busy", "paus", "resum", "heat", "level", "calib",
    "prepar", "start", "download", "check", "slic",
    "filament", "color", "material", "feed", "retract", "flush", "purg",
    "cut", "load", "wipe", "clean", "switch", "extrud", "chang",
)

# Print-task states from /work/project/getProjects & MQTT printStartStatus/workReportStatus.
# 1=printing, 2=complete, 3=cancelled/failed, 4=downloading, 5=checking, 6=preheating,
# 7=slicing, 8=filament/axis, 9=auto_leveling, 10=vibrating, 11=flow_calibrating,
# 12=drying, 13=fod, 14=waiting, 16..31=detailed stages (heating/cooling/feeding/unfeeding/
# cutting/nozzle_purging(27)/auto_refill(28)/frequency_sweeping(29)/nozzle_wiping(30)/z_offset(31)).
ACTIVE_PROJECT_STATES = {
    0, 1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14,
    16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31,
}
PAUSE_RESUME_PROJECT_STATE = 1

# Anycubic order IDs for the project control endpoint.
CONTROL_ORDERS = {"pause": 2, "resume": 3, "stop": 4}
CONTROL_VERBS = {"pause": "Pause", "resume": "Resume", "stop": "Stop"}

# The active-project record is fetched over HTTP, not MQTT. Polling it every
# few seconds keeps the controls accurate without hammering the cloud.
PROJECT_REFRESH_INTERVAL = 5.0

# --- Camera (verified 2026-10-27, Agora 2026-10-30) -------------------------
# Order 1001 returns either data.shengwang (Agora, newer firmware) or
# data.token (temporary AWS STS credentials for KVS, older firmware). On KVS
# the printer publishes on the channel named after the printer key and only
# starts sending media after MQTT video/startCapture. On Agora the order
# itself makes the printer join and publish; no MQTT command is involved.
CAMERA_OPEN_ORDER = 1001
CAMERA_CLOSE_ORDER = 1002
KVS_SERVICE = "kinesisvideo"
KVS_DEFAULT_REGION = "us-east-2"
KVS_WSS_EXPIRES = 299
KVS_REGIONS = (
    "us-east-1", "us-east-2", "us-west-2", "eu-west-1", "ap-northeast-1",
)
# The KVS ICE endpoint is a per-channel r-*.kinesisvideo host that cannot be
# known before the camera is opened, and Orca grants URLs, not host wildcards.
# Public STUN is enough for the normal home-network case and keeps the Python
# side limited to the fixed regional KVS control-plane host.
KVS_STUN_SERVERS = (
    {"urls": "stun:stun.l.google.com:19302"},
    {"urls": "stun:stun1.l.google.com:19302"},
    {"urls": "stun:stun.cloudflare.com:3478"},
)
CAMERA_FIRST_FRAME_TIMEOUT = 20.0

# Orca grants URLs/socket addresses, not host wildcards. The regional KVS
# control-plane hosts are fixed, so request the regions the Anycubic service
# uses. (The r-*.kinesisvideo ICE host and v-*.kinesisvideo WSS host are
# discovered at runtime; the WSS connection is made by the dashboard WebView,
# and the plugin uses public STUN instead of the dynamic ICE endpoint.)
# Orca canonicalizes every network URL to scheme://host. That grant covers
# every path, query and port on the host and also authorizes raw socket events
# for it, so one entry per host is enough. The old bare-host, :port and
# ("host", port) variants are only needed by older Orca builds and made the
# single permission dialog overflow small screens.
KVS_HTTP_PERMISSIONS = [
    "https://kinesisvideo.%s.amazonaws.com" % region for region in KVS_REGIONS
]


# --- Agora ("shengwang") camera ---------------------------------------------
# Newer Anycubic printers publish their camera over Agora SD-RTN instead of
# AWS Kinesis Video Streams. The camera order itself is unchanged, but the
# cloud only returns the Agora block when the request advertises
# shengwang_rtc_support. Without that flag it answers "Video service upgraded.
# Update the slicer to enable." even for printers that still use KVS.
#
# The signaling protocol below is Agora's Web SDK wire format (v4.24.0), as
# reconstructed by the hass-anycubic project. The browser stays the WebRTC
# peer: Python only performs the HTTP/WebSocket signaling handshake and builds
# the SDP answer. The edge websocket is opened by the dashboard, because Orca's
# plugin sandbox cannot grant the dynamic *.edge.agora.io host.
AGORA_AP_PATH = "/api/v2/transpond/webrtc?v=2"
AGORA_AP_DOMAINS = (
    "webrtc2-ap-web-1.agora.io",
    "webrtc2-2.ap.sd-rtn.com",
)
AGORA_AP_BACKUPS = (
    "webrtc2-ap-web-3.agora.io",
    "webrtc2-4.ap.sd-rtn.com",
)
AGORA_AP_TIMEOUT = 7.0
AGORA_JOIN_TIMEOUT = 20.0
AGORA_STREAM_ANNOUNCE_TIMEOUT = 10.0
AGORA_PING_INTERVAL = 3.0
AGORA_SDK_VERSION = "4.24.0"
AGORA_CHANNEL_MODE = "live"
AGORA_CHANNEL_CODEC = "h264"
AGORA_ROLE = "host"
AGORA_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
# Agora's 1024-bit channel-key wrapping key, from agora-rtc-sdk-ng 4.24.0.
AGORA_PUBLIC_KEY_B64 = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDCMnXAHkKIGAM+x4N22gCI+Wyu"
    "STM9ztkT3uYslTT2PuKmZfPzhH6kVdO7PTjGCOZnAsyb3oTtWat0KcxQ4jxvqQV+"
    "HvYl3iI1Yd4vl2c3qRMJPLtRDfNxa2Mcxgq7e9aEUibzdd0st+OJAy3tOj/Y0aVy"
    "xQiYDz3vqa6bP29adwIDAQAB"
)
AGORA_AP_HTTP_PERMISSIONS = [
    "https://" + host for host in AGORA_AP_DOMAINS + AGORA_AP_BACKUPS
]


# ============================================================================
# Small helpers
# ============================================================================

def _now() -> float:
    return time.time()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fmt_size(num: float) -> str:
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return ("%d %s" % (num, unit)) if unit == "B" else ("%.1f %s" % (num, unit))
        num /= 1024.0
    return "%.1f GB" % num


def _jwt_payload(token: str) -> dict:
    """Decode (without verifying) the payload of a JWT."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
    except Exception:
        return {}


_JWT_TOKEN_RE = None


def _extract_access_token(text: str) -> str:
    """Pull a raw JWT out of pasted text (URL, id_token=..., quotes, whitespace)."""
    global _JWT_TOKEN_RE
    value = str(text or "").strip().strip("\"'")
    if not value:
        return ""
    if _JWT_TOKEN_RE is None:
        import re
        _JWT_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
    match = _JWT_TOKEN_RE.search(value)
    return match.group(0) if match else value


def _jwt_exp(token: str) -> int:
    try:
        return int(_jwt_payload(token).get("exp", 0))
    except Exception:
        return 0


_LOG_TOKEN_RE = re.compile(
    r"id_token=(eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)
_ANY_RS256_RE = re.compile(
    r"(eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)


def _token_from_log_text(content: str):
    """Return the newest RS256 token found in log/config text (URL, JSON, or raw)."""
    text = content or ""
    matches = [m for m in _LOG_TOKEN_RE.findall(text) if len(m) >= 100]
    if matches:
        return matches[-1]
    raw_matches = [m for m in _ANY_RS256_RE.findall(text) if len(m) >= 100]
    if raw_matches:
        return raw_matches[-1]
    return None


def _find_anycubic_log_token():
    """Search Anycubic Slicer Next logs (.log, .log.0, .txt) and configs for an RS256 token."""
    import glob
    log_dirs = [
        os.path.expanduser("~/Library/Application Support/AnycubicSlicerNext/log"),
        os.path.expanduser("~/Library/Application Support/Anycubic Slicer Next/log"),
        os.path.expanduser("~/.config/AnycubicSlicerNext/log"),
        os.path.expanduser("~/.config/Anycubic Slicer Next/log"),
    ]
    config_dirs = [
        os.path.expanduser("~/Library/Application Support/AnycubicSlicerNext"),
        os.path.expanduser("~/Library/Application Support/Anycubic Slicer Next"),
        os.path.expanduser("~/.config/AnycubicSlicerNext"),
        os.path.expanduser("~/.config/Anycubic Slicer Next"),
    ]
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        for base in (appdata, localappdata):
            if base:
                log_dirs.extend([
                    os.path.join(base, "AnycubicSlicerNext", "log"),
                    os.path.join(base, "Anycubic Slicer Next", "log"),
                ])
                config_dirs.extend([
                    os.path.join(base, "AnycubicSlicerNext"),
                    os.path.join(base, "Anycubic Slicer Next"),
                ])

    candidates = []
    for log_dir in log_dirs:
        if not os.path.isdir(log_dir):
            continue
        for pattern in ("*.log*", "*.txt"):
            for path in glob.glob(os.path.join(log_dir, pattern)):
                if os.path.isfile(path) and not path.lower().endswith(".enc"):
                    candidates.append(path)
    # Deduplicate and scan newest log files first (covers .log and .log.0 on macOS v2.0.0.7+)
    seen = set()
    unique_logs = []
    for p in candidates:
        if p not in seen:
            seen.add(p)
            unique_logs.append(p)
    unique_logs.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    for log_file in unique_logs[:15]:
        try:
            with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            found = _token_from_log_text(content)
            if found:
                return found
        except Exception:
            continue

    # Fallback: check top-level config/json files in AnycubicSlicerNext data dir
    for cfg_dir in config_dirs:
        if not os.path.isdir(cfg_dir):
            continue
        for pattern in ("*.conf", "*.json"):
            for path in sorted(
                glob.glob(os.path.join(cfg_dir, pattern)),
                key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0,
                reverse=True,
            )[:8]:
                try:
                    if not os.path.isfile(path) or os.path.getsize(path) > 4 * 1024 * 1024:
                        continue
                    with open(path, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                    found = _token_from_log_text(content)
                    if found:
                        return found
                except Exception:
                    continue
    return None


def _anycubic_log_dir():
    """Return the Anycubic Slicer Next log directory, or None if not found."""
    import os
    candidates = [
        os.path.expanduser("~/Library/Application Support/AnycubicSlicerNext/log"),
        os.path.expanduser("~/Library/Application Support/Anycubic Slicer Next/log"),
        os.path.expanduser("~/.config/AnycubicSlicerNext/log"),
        os.path.expanduser("~/.config/Anycubic Slicer Next/log"),
    ]
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.extend([
                os.path.join(appdata, "AnycubicSlicerNext", "log"),
                os.path.join(appdata, "Anycubic Slicer Next", "log"),
            ])
    for d in candidates:
        if os.path.isdir(d):
            return d
    return None


def _signature(ts: str, nonce: str, version: str = XX_VERSION) -> str:
    prehash = KEY_A + ts + version + KEY_B + nonce + KEY_A
    return hashlib.md5(prehash.encode("utf-8")).hexdigest().upper()


def _http_json(method: str, path: str, body=None, token: str = "", timeout: int = 20, _relogin: bool = False):
    """Perform a signed Anycubic cloud API request, return parsed JSON dict.

    Handles server-side token rotation (code 10001): the workbench JWT may say
    it is valid for months while the cloud has already rotated it. On code 10001
    we drop the dead token, exchange the cached RS256 token once (with a 60 s
    cooldown to avoid login storms), and retry the original request.

    The ``_relogin`` parameter is internal: when True the function is being called
    from within a relogin attempt (e.g. from ``login_with_rs256``) and must not
    trigger another relogin cycle even if the login endpoint returns 10001.
    """
    from urllib import request as urlrequest
    from urllib import error as urlerror

    def _make_request(tok: str):
        ts = str(int(_now() * 1000))
        nonce = uuid.uuid4().hex
        headers = {
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json; charset=UTF-8" if method != "GET"
            else "application/x-www-form-urlencoded",
            "User-Agent": "AnycubicSlicerNext/2.5.8.6 (pcf; anycubic-cloud-plugin)",
            "XX-Device-Type": DEVICE_TYPE,
            "XX-IS-CN": IS_CN,
            "XX-LANGUAGE": LANGUAGE,
            "XX-Nonce": nonce,
            "XX-Signature": _signature(ts, nonce),
            "XX-Timestamp": ts,
            "XX-Version": XX_VERSION,
        }
        if tok:
            headers["XX-Token"] = tok

        data = None
        if body is not None and method != "GET":
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")

        req = urlrequest.Request(
            CLOUD_BASE + GATEWAY_PREFIX + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urlerror.HTTPError as exc:
            body_text = exc.read().decode("utf-8", "replace") if exc.fp else ""
            raise RuntimeError("HTTP %s %s: %s" % (exc.code, exc.reason, body_text))
        return json.loads(raw)

    # First attempt with the provided token
    try:
        payload = _make_request(token)
    except RuntimeError as exc:
        # Network error, not an auth error — bubble up
        raise

    if payload.get("code") != 10001:
        return payload

    # Server says the workbench token is expired (code 10001).
    # Drop it so is_logged_in() returns False and the login script opens.
    with STATE.lock:
        STATE.workbench_token = ""
        STATE.token_exp = 0
        # Remember the RS256 token we have (if any) for a single re-login attempt.
        rs256 = STATE.rs256_token or ""
        last_attempt = STATE._last_relogin_attempt

    # Don't retry on the login endpoint itself (would loop), unless we are
    # already inside a relogin attempt (then we just return the error).
    if path == LOGIN_PATH and not _relogin:
        return payload

    # Cooldown: only one re-login attempt per 60 seconds.
    if rs256 and (_now() - last_attempt) >= 60.0:
        with STATE.lock:
            STATE._last_relogin_attempt = _now()
        try:
            ok, message = login_with_rs256(rs256)
        except Exception:
            ok = False
        if ok:
            # Retry the original request with the fresh workbench token.
            with STATE.lock:
                new_token = STATE.workbench_token
            try:
                return _make_request(new_token)
            except RuntimeError:
                pass  # fall through to return the original 10001

    return payload


# ----------------------------------------------------------------------------
# AWS SigV4 (dependency-free)
# ----------------------------------------------------------------------------
# The camera uses two AWS APIs:
#   * Kinesis Video control plane (POST, fixed regional host) to look up the
#     channel ARN and the viewer WSS endpoint.
#   * A presigned WSS URL for the signaling channel. The URL contains the
#     temporary session token and must be generated in Python; the dashboard
#     only ever receives the signed URL, never the AWS secret key.

def _aws_quote(value, safe="-_.~"):
    from urllib.parse import quote
    return quote(str(value), safe=safe)


def _aws_canonical_query(params):
    return "&".join(
        "%s=%s" % (_aws_quote(key), _aws_quote(value))
        for key, value in sorted(params.items())
    )


def _aws_signing_key(secret_key, date_stamp, region, service):
    key = ("AWS4" + secret_key).encode("utf-8")
    for part in (date_stamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).digest()
    return key


def _aws_sigv4_headers(method, url, body, region, service, creds, now=None):
    """Return the headers for a SigV4-signed AWS REST-JSON request."""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = parts.netloc
    canonical_uri = _aws_quote(parts.path or "/", safe="/-_.~")
    canonical_query = ""
    payload = body or b""
    payload_hash = hashlib.sha256(payload).hexdigest()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", now or time.gmtime())
    date_stamp = stamp[:8]
    headers = {
        "host": host,
        "x-amz-date": stamp,
        "x-amz-security-token": creds["session_token"],
    }
    if body is not None:
        headers["content-type"] = "application/json"
    signed_headers = sorted(headers)
    canonical_headers = "".join(
        "%s:%s\n" % (key, " ".join(str(headers[key]).split()))
        for key in signed_headers
    )
    canonical_request = "\n".join([
        method.upper(), canonical_uri, canonical_query,
        canonical_headers, ";".join(signed_headers), payload_hash,
    ])
    scope = "%s/%s/%s/aws4_request" % (date_stamp, region, service)
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", stamp, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signing_key = _aws_signing_key(
        creds["secret_key"], date_stamp, region, service)
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    headers["Authorization"] = (
        "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
        % (creds["access_key"], scope, ";".join(signed_headers), signature)
    )
    return headers


def _aws_presign_url(base_url, params, region, service, creds,
                     expires=KVS_WSS_EXPIRES, now=None):
    """Create a SigV4 presigned URL (used for the KVS WebSocket endpoint)."""
    from urllib.parse import urlsplit

    parts = urlsplit(base_url)
    host = parts.netloc
    path = parts.path or "/"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", now or time.gmtime())
    date_stamp = stamp[:8]
    scope = "%s/%s/%s/aws4_request" % (date_stamp, region, service)
    query = dict(params)
    query.update({
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": "%s/%s" % (creds["access_key"], scope),
        "X-Amz-Date": stamp,
        "X-Amz-Expires": str(int(expires)),
        "X-Amz-SignedHeaders": "host",
    })
    if creds.get("session_token"):
        query["X-Amz-Security-Token"] = creds["session_token"]
    canonical_query = _aws_canonical_query(query)
    canonical_request = "\n".join([
        "GET", path, canonical_query,
        "host:%s\n" % host, "host", hashlib.sha256(b"").hexdigest(),
    ])
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", stamp, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signing_key = _aws_signing_key(
        creds["secret_key"], date_stamp, region, service)
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    query["X-Amz-Signature"] = signature
    return "%s://%s%s?%s" % (
        parts.scheme, host, path, _aws_canonical_query(query))


def _aws_request_json(region, path, body, creds, timeout=20):
    """POST a REST-JSON request to the Kinesis Video control plane."""
    from urllib import error as urlerror, request as urlrequest

    host = "kinesisvideo.%s.amazonaws.com" % region
    url = "https://%s%s" % (host, path)
    data = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = _aws_sigv4_headers(
        "POST", url, data, region, KVS_SERVICE, creds)
    req = urlrequest.Request(url, data=data, headers=headers, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urlerror.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:500]
        except Exception:
            pass
        raise RuntimeError(
            "AWS request failed (HTTP %s): %s"
            % (exc.code, detail or exc.reason))
    except Exception as exc:
        raise RuntimeError("AWS request failed: %s" % exc)
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        raise RuntimeError("AWS returned an unexpected response.")


def _camera_credentials(token_data):
    """Normalise the order-1001 credential blob into the AWS field names."""
    data = token_data if isinstance(token_data, dict) else {}
    region = str(data.get("region") or KVS_DEFAULT_REGION)
    access_key = str(data.get("tmpSecretId") or "")
    secret_key = str(data.get("tmpSecretKey") or "")
    session_token = str(data.get("sessionToken") or "")
    if not access_key or not secret_key or not session_token:
        raise RuntimeError(
            "The camera token response did not include AWS credentials.")
    return {
        "region": region,
        "access_key": access_key,
        "secret_key": secret_key,
        "session_token": session_token,
    }


def _kvs_channel_arn(channel_name, creds):
    response = _aws_request_json(
        creds["region"], "/describeSignalingChannel",
        {"ChannelName": channel_name}, creds)
    info = response.get("ChannelInfo") or {}
    arn = info.get("ChannelARN") or ""
    if not arn:
        raise RuntimeError("AWS did not return a signaling channel ARN.")
    return arn


def _kvs_wss_endpoint(channel_arn, creds):
    response = _aws_request_json(
        creds["region"], "/getSignalingChannelEndpoint",
        {
            "ChannelARN": channel_arn,
            "SingleMasterChannelEndpointConfiguration": {
                "Protocols": ["WSS"],
                "Role": "VIEWER",
            },
        },
        creds,
    )
    for entry in response.get("ResourceEndpointList") or []:
        if str(entry.get("Protocol") or "").upper() == "WSS":
            endpoint = entry.get("ResourceEndpoint") or ""
            if endpoint:
                return endpoint
    raise RuntimeError("AWS did not return a WSS signaling endpoint.")


# ----------------------------------------------------------------------------
# Agora (shengwang) signaling
# ----------------------------------------------------------------------------
# The cloud camera handshake has three hops:
#   1. POST /work/operation/sendOrder {order_id:"1001", shengwang_rtc_support}
#      returns data.shengwang (appid, channel, rtc_token, client_uid, ...).
#   2. POST Agora's access point to turn that channel into an edge address.
#   3. The dashboard opens a websocket to the edge and relays the Agora
#      join/answer frames; Python builds the ORTC join and the SDP answer.
# The browser is the WebRTC peer, so the AES channel key is wrapped for the
# edge (RSA-OAEP/SHA-256) and the media arrives as ordinary DTLS-SRTP.

class AgoraCredentials:
    """One camera session's short-lived Agora join credentials."""

    def __init__(self, appid, channel, rtc_token, client_uid,
                 device_uid=None, encryption_key="", encryption_mode="",
                 encryption_kdf_salt="", event_id="", msgid="",
                 printer_id=0):
        self.appid = str(appid or "")
        self.channel = str(channel or "")
        self.rtc_token = str(rtc_token or "")
        self.client_uid = int(client_uid or 0)
        self.device_uid = int(device_uid) if device_uid is not None else None
        self.encryption_key = str(encryption_key or "")
        self.encryption_mode = str(encryption_mode or "")
        self.encryption_kdf_salt = str(encryption_kdf_salt or "")
        self.event_id = str(event_id or "")
        self.msgid = str(msgid or "")
        self.printer_id = int(printer_id or 0)

    @property
    def web_encryption_mode(self):
        return self.encryption_mode.lower().replace("_", "-")

    @property
    def is_encrypted(self):
        return bool(
            self.encryption_mode
            and self.encryption_mode.lower() != "none"
            and self.encryption_key
        )

    def __repr__(self):
        return (
            "AgoraCredentials(appid=%s, channel=%s, uid=%s, mode=%s)"
            % (self.appid, self.channel, self.client_uid,
               self.encryption_mode or "none")
        )


def _agora_credentials(order_data, printer_id=0):
    """Parse the order-1001 data block into AgoraCredentials, or None."""
    data = order_data if isinstance(order_data, dict) else {}
    block = data.get("shengwang")
    if not isinstance(block, dict) or not block:
        return None
    appid = block.get("appid") or ""
    channel = block.get("channel") or ""
    token = block.get("rtc_token") or ""
    uid = _as_int(block.get("client_uid") or block.get("uid"))
    if not appid or not channel or not token or not uid:
        raise RuntimeError(
            "The camera response did not include usable Agora credentials.")
    device = data.get("shengwang_device")
    if not isinstance(device, dict):
        device = {}
    return AgoraCredentials(
        appid=appid,
        channel=channel,
        rtc_token=token,
        client_uid=uid,
        device_uid=device.get("uid", block.get("uid")),
        encryption_key=block.get("encryption_key") or "",
        encryption_mode=block.get("encryption_mode") or "",
        encryption_kdf_salt=block.get("encryption_kdf_salt") or "",
        event_id=block.get("event_id") or "",
        msgid=data.get("msgid") or "",
        printer_id=printer_id,
    )


def _agora_ap_post(host, body):
    """POST one choose-server request to an Agora access point."""
    from urllib import request as urlrequest

    boundary = "----anycubic" + uuid.uuid4().hex
    blob = json.dumps(body, separators=(",", ":")).encode("utf-8")
    data = (
        ("--%s\r\nContent-Disposition: form-data; name=\"request\"\r\n"
         "Content-Type: application/json\r\n\r\n") % boundary
    ).encode("utf-8") + blob + ("\r\n--%s--\r\n" % boundary).encode("utf-8")
    req = urlrequest.Request(
        "https://%s%s" % (host, AGORA_AP_PATH),
        data=data,
        headers={
            "Accept": "*/*",
            "Content-Type": "multipart/form-data; boundary=%s" % boundary,
        },
        method="POST",
    )
    with urlrequest.urlopen(req, timeout=AGORA_AP_TIMEOUT) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw)


def _agora_parse_ap(payload):
    """Turn an access-point response into the block the join echoes back."""
    bodies = payload.get("response_body") or []
    if not bodies:
        raise RuntimeError("Agora's access point returned no response body.")
    base_detail = payload.get("detail") or {}
    blocks = {}
    rejected = []
    for item in bodies:
        buffer = item.get("buffer") or {}
        try:
            code = int(buffer.get("code", -1))
        except Exception:
            code = -1
        if code != 0:
            # The rejected buffer's detail echoes the credential, so never
            # put it in an error the dashboard or a log can show.
            rejected.append(str(code))
            continue

        detail = dict(base_detail)
        detail.update(buffer.get("detail") or {})
        fingerprints = [
            value.strip()
            for value in str(detail.get("19", "")).split(";")
            if value.strip()
        ]
        addresses = []
        for index, edge in enumerate(buffer.get("edges_services") or []):
            ip = edge.get("ip")
            port = edge.get("port")
            if not ip or not port:
                continue
            try:
                port = int(port)
            except Exception:
                continue
            addresses.append({
                "ip": str(ip),
                "port": port,
                "ticket": str(buffer.get("cert") or ""),
                "fingerprint": (
                    fingerprints[index] if index < len(fingerprints) else ""),
            })
        try:
            flag = int(buffer.get("flag", 0))
        except Exception:
            flag = 0
        blocks[flag] = {
            "code": code,
            "uid": _as_int(buffer.get("uid")),
            "cid": _as_int(buffer.get("cid")),
            "cname": str(buffer.get("cname") or ""),
            "ticket": str(buffer.get("cert") or ""),
            "flag": flag,
            "opid": _as_int(payload.get("opid")),
            "server_ts": _as_int(
                payload.get("enter_ts") or int(_now() * 1000)),
            "detail": detail,
            "addresses": addresses,
        }
    if not blocks:
        raise RuntimeError(
            "Agora rejected the camera token (%s)."
            % (", ".join(rejected[:2]) or "no service block"))
    chosen = blocks.get(4096) or next(iter(blocks.values()))
    if not chosen["addresses"]:
        raise RuntimeError("Agora returned no camera edge address.")
    return chosen


def _agora_choose_server(credentials):
    """Ask Agora which SD-RTN edge serves this channel."""
    body = {
        "appid": credentials.appid,
        "client_ts": int(_now() * 1000),
        "opid": uuid.uuid4().int % 1000000000000,
        "sid": uuid.uuid4().hex.upper(),
        "request_bodies": [{
            "uri": 22,
            "buffer": {
                "cname": credentials.channel,
                "detail": {"11": "CN,GLOBAL", "17": "1", "22": "CN,GLOBAL"},
                "key": credentials.rtc_token,
                "service_ids": [11, 26],
                "uid": credentials.client_uid,
            },
        }],
    }
    errors = []
    for host in AGORA_AP_DOMAINS + AGORA_AP_BACKUPS:
        try:
            return _agora_parse_ap(_agora_ap_post(host, body))
        except Exception as exc:
            errors.append("%s: %s" % (host, exc))
    raise RuntimeError(
        "Could not reach Agora's camera service: " + "; ".join(errors))


def _agora_id():
    return uuid.uuid4().hex[:6]


# ============================================================================
# RSA (standard library only)
# ============================================================================
# The MQTT password and Agora's channel-key wrap are both RSA *public-key*
# operations. They used `cryptography`, whose wheels ship a compiled `_rust`
# extension: OrcaSlicer's Microsoft Store (MSIX) build embeds a Python that
# cannot load it ("DLL load failed while importing _rust"), which took out MQTT
# and the camera. Both operations need only big-integer arithmetic, so they are
# done here with pow() and hashlib instead, and cryptography is no longer
# imported or installed. The smoke test checks the outputs against
# `cryptography` whenever that library is importable.


def _der_load_tlv(buf, offset):
    """Read one DER TLV. Returns ``(tag, value, next_offset)``."""
    if not 0 <= offset < len(buf):
        raise ValueError("truncated DER")
    tag = buf[offset]
    offset += 1
    if tag & 0x1F == 0x1F:
        raise ValueError("high tag numbers are not supported")
    if offset >= len(buf):
        raise ValueError("truncated DER length")
    if buf[offset] & 0x80:
        count = buf[offset] & 0x7F
        offset += 1
        if count == 0 or count > 4 or offset + count > len(buf):
            raise ValueError("unsupported DER length")
        length = int.from_bytes(buf[offset:offset + count], "big")
        offset += count
    else:
        length = buf[offset]
        offset += 1
    if offset + length > len(buf):
        raise ValueError("truncated DER value")
    return tag, buf[offset:offset + length], offset + length


def _rsa_numbers_from_spki(der):
    """Return ``(n, e)`` from a DER SubjectPublicKeyInfo holding an RSA key."""
    tag, body, _ = _der_load_tlv(der, 0)
    if tag != 0x30:
        raise ValueError("not a DER sequence")
    tag, _algorithm, after = _der_load_tlv(body, 0)
    if tag != 0x30:
        raise ValueError("missing algorithm identifier")
    tag, bitstring, _ = _der_load_tlv(body, after)
    if tag != 0x03 or not bitstring:
        raise ValueError("missing public key bits")
    if bitstring[0] != 0:
        raise ValueError("unused bits in the key are not zero")
    tag, key, _ = _der_load_tlv(bitstring[1:], 0)
    if tag != 0x30:
        raise ValueError("not an RSA public key")
    tag, modulus, offset = _der_load_tlv(key, 0)
    if tag != 0x02:
        raise ValueError("missing RSA modulus")
    tag, exponent, _ = _der_load_tlv(key, offset)
    if tag != 0x02:
        raise ValueError("missing RSA exponent")
    return int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")


_PEM_BLOCK = re.compile(
    r"-----BEGIN [^-]+-----(.*?)-----END [^-]+-----", re.S)


def _rsa_numbers(data):
    """Accept a PEM string/bytes or raw DER and return ``(n, e)``."""
    if isinstance(data, str):
        data = data.encode("ascii", "replace")
    match = _PEM_BLOCK.search(data.decode("ascii", "replace"))
    if match:
        try:
            data = base64.b64decode("".join(match.group(1).split()), validate=True)
        except Exception as exc:
            raise ValueError("bad base64 in PEM: %s" % exc)
    return _rsa_numbers_from_spki(bytes(data))


def _rsa_random(length, rng=None):
    """Random, non-zero filler bytes; ``rng`` makes tests deterministic."""
    if length <= 0:
        return b""
    if rng is None:
        chunk = bytearray(os.urandom(length))
        for index in range(len(chunk)):
            while chunk[index] == 0:
                chunk[index] = os.urandom(1)[0]
        return bytes(chunk)
    out = bytearray()
    while len(out) < length:
        out.extend(rng(length - len(out)))
    return bytes(out[:length])


def _rsa_message_length(n):
    return (n.bit_length() + 7) // 8


def _rsa_pkcs1v15_encrypt(n, e, plaintext, rng=None):
    """EMSA-PKCS1-v1_5 encryption with the public key ``(n, e)``."""
    size = _rsa_message_length(n)
    body = (plaintext if isinstance(plaintext, (bytes, bytearray))
            else str(plaintext).encode("utf-8"))
    if len(body) > size - 11:
        raise ValueError("message too long for this RSA key")
    filler = _rsa_random(size - len(body) - 3, rng)
    block = b"\x00\x02" + filler + b"\x00" + body
    return pow(int.from_bytes(block, "big"), e, n).to_bytes(size, "big")


def _mgf1(seed, length, algorithm=hashlib.sha256):
    out = b""
    counter = 0
    while len(out) < length:
        out += algorithm(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
    return out[:length]


def _xor_bytes(left, right):
    return bytes(a ^ b for a, b in zip(left, right))


def _rsa_oaep_sha256_encrypt(n, e, plaintext, label=b"", rng=None):
    """RSAES-OAEP encryption with SHA-256 for both hashes and the mask."""
    size = _rsa_message_length(n)
    digest_size = hashlib.sha256().digest_size
    body = (plaintext if isinstance(plaintext, (bytes, bytearray))
            else str(plaintext).encode("utf-8"))
    if len(body) > size - 2 * digest_size - 2:
        raise ValueError("message too long for this RSA key")
    label_hash = hashlib.sha256(bytes(label)).digest()
    data_block = (label_hash
                  + b"\x00" * (size - len(body) - 2 * digest_size - 2)
                  + b"\x01" + body)
    seed = _rsa_random(digest_size, rng)
    masked_db = _xor_bytes(data_block, _mgf1(seed, len(data_block)))
    masked_seed = _xor_bytes(seed, _mgf1(masked_db, digest_size))
    return pow(int.from_bytes(
        b"\x00" + masked_seed + masked_db, "big"), e, n).to_bytes(size, "big")


def _agora_wrap_key(encryption_key):
    """RSA-OAEP/SHA-256 wrap the raw channel string for the join message."""
    if not encryption_key:
        raise RuntimeError("Agora's channel is encrypted but no key was sent.")
    try:
        numbers = _rsa_numbers(base64.b64decode(AGORA_PUBLIC_KEY_B64))
    except Exception as exc:
        raise RuntimeError("Could not load Agora's channel key: %s" % exc)
    plaintext = encryption_key.encode("utf-8")
    # A 1024-bit key leaves 62 bytes after OAEP/SHA-256 overhead; a valid
    # Anycubic key is 32 ASCII characters.
    if len(plaintext) > 62:
        raise RuntimeError("The Agora channel key is too long to wrap.")
    wrapped = _rsa_oaep_sha256_encrypt(numbers[0], numbers[1], plaintext)
    return base64.b64encode(wrapped).decode("ascii")


def _agora_validate_salt(salt):
    """Agora's KDF salt is base64 for exactly 32 bytes; pass it through."""
    try:
        raw = base64.b64decode(salt, validate=True)
    except Exception:
        raise RuntimeError("Agora's channel salt is not valid base64.")
    if len(raw) != 32:
        raise RuntimeError("Agora's channel salt has the wrong length.")
    return salt


# --- SDP <-> ORTC -----------------------------------------------------------
# Agora's join message carries an ORTC object, not SDP. These helpers are a
# dependency-free port of the parser used by hass-anycubic (MIT), itself based
# on the Agora Web SDK. The browser's offer and the gateway's answer are the
# only two SDP documents involved.

_SDP_DIRECTIONS = frozenset(
    {"sendrecv", "sendonly", "recvonly", "inactive"})
_SDP_SCALARS = {
    "ice-ufrag": "iceUfrag",
    "ice-pwd": "icePwd",
    "ice-options": "iceOptions",
    "setup": "setup",
    "mid": "mid",
}


def _sdp_parse(sdp):
    session = {"media": []}
    scope = session
    for raw_line in str(sdp or "").splitlines():
        line = raw_line.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        kind, value = line[0], line[2:]
        if kind == "m":
            scope = _sdp_new_media(session, value)
        elif kind == "a":
            _sdp_parse_attribute(scope, session, value)
        elif kind == "v":
            session["version"] = value
        elif kind == "s":
            session["name"] = value
        elif kind == "o":
            parts = value.split()
            if len(parts) >= 6:
                session["origin"] = {
                    "username": parts[0], "sessionId": parts[1],
                    "sessionVersion": parts[2], "netType": parts[3],
                    "ipVer": parts[4], "address": parts[5],
                }
    return session


def _sdp_new_media(session, value):
    parts = value.split()
    if len(parts) < 3:
        raise RuntimeError("The camera offer has a malformed media line.")
    try:
        port = int(parts[1])
    except ValueError:
        raise RuntimeError("The camera offer has a malformed media port.")
    media = {
        "type": parts[0], "port": port, "protocol": parts[2],
        "payloads": " ".join(parts[3:]), "rtp": [], "fmtp": [],
        "rtcpFb": [], "ext": [], "fingerprints": [],
    }
    session["media"].append(media)
    return media


def _sdp_parse_attribute(scope, session, value):
    name, sep, rest = value.partition(":")
    payload = rest if sep else None
    if name in _SDP_DIRECTIONS:
        scope["direction"] = name
        return
    if name == "extmap-allow-mixed":
        session["extmapAllowMixed"] = True
        return
    if name == "rtcp-mux":
        scope["rtcpMux"] = True
        return
    if name in _SDP_SCALARS and payload is not None:
        scope[_SDP_SCALARS[name]] = payload
        return
    if payload is None:
        return
    if name == "fingerprint":
        parts = payload.split()
        if len(parts) >= 2:
            entry = {"hash": parts[0], "fingerprint": parts[1]}
            scope.setdefault("fingerprints", []).append(entry)
            scope["fingerprint"] = entry
    elif name == "rtpmap":
        parts = payload.split(None, 1)
        if len(parts) < 2:
            return
        try:
            payload_type = int(parts[0])
        except ValueError:
            return
        fields = parts[1].split("/")
        scope.setdefault("rtp", []).append({
            "payload": payload_type,
            "codec": fields[0],
            "rate": (int(fields[1])
                     if len(fields) > 1 and fields[1].isdigit() else 90000),
            "encoding": fields[2] if len(fields) > 2 else None,
        })
    elif name == "fmtp":
        parts = payload.split(None, 1)
        if not parts:
            return
        try:
            payload_type = int(parts[0])
        except ValueError:
            return
        scope.setdefault("fmtp", []).append({
            "payload": payload_type,
            "config": parts[1] if len(parts) > 1 else "",
        })
    elif name == "rtcp-fb":
        parts = payload.split()
        if len(parts) < 2:
            return
        if parts[0] == "*":
            payload_type = "*"
        else:
            try:
                payload_type = int(parts[0])
            except ValueError:
                return
        scope.setdefault("rtcpFb", []).append({
            "payload": payload_type,
            "type": parts[1],
            "subtype": " ".join(parts[2:]) if len(parts) > 2 else None,
        })
    elif name == "extmap":
        parts = payload.split()
        if len(parts) < 2:
            return
        try:
            entry = int(parts[0].split("/", 1)[0])
        except ValueError:
            return
        scope.setdefault("ext", []).append({
            "value": entry, "uri": parts[1]})
    elif name == "candidate":
        parts = payload.removeprefix("candidate:").split()
        if len(parts) < 8 or parts[6] != "typ":
            return
        try:
            candidate = {
                "foundation": parts[0],
                "protocol": parts[2],
                "priority": int(parts[3]),
                "ip": parts[4],
                "port": int(parts[5]),
                "type": parts[7],
            }
        except (TypeError, ValueError):
            return
        scope.setdefault("candidates", []).append(candidate)
    elif name == "group":
        parts = payload.split()
        if parts:
            session.setdefault("groups", []).append({
                "type": parts[0], "mids": " ".join(parts[1:])})
    elif name == "msid-semantic":
        parts = payload.split()
        if parts:
            session["msidSemantic"] = {
                "semantic": parts[0],
                "token": parts[1] if len(parts) > 1 else "",
            }


def _sdp_capabilities():
    return {
        "audioCodecs": [], "audioExtensions": [],
        "videoCodecs": [], "videoExtensions": [],
    }


def _sdp_codec(rtp, media):
    payload_type = rtp["payload"]
    feedbacks = [
        {"type": item["type"], "parameter": item["subtype"]}
        for item in media.get("rtcpFb", [])
        if item["payload"] in (payload_type, "*")
    ]
    parameters = {}
    for item in media.get("fmtp", []):
        if item["payload"] != payload_type:
            continue
        for part in str(item.get("config", "")).split(";"):
            key, sep, value = part.partition("=")
            if sep:
                parameters[key.strip()] = value.strip()
    return {
        "payloadType": payload_type,
        "rtpMap": {
            "encodingName": rtp["codec"],
            "clockRate": rtp["rate"],
            "encodingParameters": rtp["encoding"],
        },
        "rtcpFeedbacks": feedbacks,
        "fmtp": {"parameters": parameters},
    }


def _sdp_transport(session):
    ice = {}
    dtls = {}
    candidates = []
    for scope in list(session.get("media", [])) + [session]:
        if not ice and scope.get("iceUfrag"):
            ice = {
                "iceUfrag": scope.get("iceUfrag"),
                "icePwd": scope.get("icePwd"),
            }
        if not dtls and scope.get("fingerprints"):
            dtls = {
                "fingerprints": [
                    {"hashFunction": item["hash"],
                     "fingerprint": item["fingerprint"]}
                    for item in scope["fingerprints"]
                ],
            }
        for candidate in scope.get("candidates", []):
            if candidate not in candidates:
                candidates.append(candidate)
    if candidates:
        ice["candidates"] = candidates
    dtls["role"] = "client"
    return ice, dtls


def _sdp_offer_to_ortc(session):
    ice, dtls = _sdp_transport(session)
    if not ice.get("iceUfrag") or not ice.get("icePwd"):
        raise RuntimeError("The camera offer carries no ICE credentials.")
    if not dtls.get("fingerprints"):
        raise RuntimeError("The camera offer carries no DTLS fingerprint.")
    send = _sdp_capabilities()
    recv = _sdp_capabilities()
    for media in session.get("media", []):
        media_type = media.get("type")
        if media_type not in ("audio", "video"):
            continue
        codecs = [_sdp_codec(rtp, media) for rtp in media.get("rtp", [])]
        extensions = [
            {"entry": item["value"], "extensionName": item["uri"]}
            for item in media.get("ext", [])
        ]
        direction = media.get("direction", "sendrecv")
        if direction == "sendonly":
            targets = [send]
        elif direction == "recvonly":
            targets = [recv]
        elif direction == "inactive":
            targets = []
        else:
            targets = [send, recv]
        for target in targets:
            target["%sCodecs" % media_type].extend(codecs)
            target["%sExtensions" % media_type].extend(extensions)
    return {
        "iceParameters": ice,
        "dtlsParameters": dtls,
        "rtpCapabilities": {"send": send, "recv": recv},
        "version": "2",
    }


def _sdp_parse_offer(offer_sdp):
    session = _sdp_parse(offer_sdp)
    media_sections = session.get("media", [])
    if not media_sections:
        raise RuntimeError("The camera offer contains no media sections.")
    ice, _ = _sdp_transport(session)
    audio_extensions = []
    video_extensions = []
    for media in media_sections:
        if media.get("type") == "video":
            target = video_extensions
        elif media.get("type") == "audio":
            target = audio_extensions
        else:
            continue
        target.extend(
            {"entry": item["value"], "extensionName": item["uri"]}
            for item in media.get("ext", [])
        )
    bundle_mids = " ".join(
        str(item.get("mid", index))
        for index, item in enumerate(media_sections))
    for group in session.get("groups", []):
        if group.get("type") == "BUNDLE":
            bundle_mids = group["mids"]
            break
    return {
        "parsed": session,
        "media": media_sections,
        "ice_ufrag": ice.get("iceUfrag") or "",
        "ice_pwd": ice.get("icePwd") or "",
        "bundle_mids": bundle_mids,
        "extmap_allow_mixed": bool(session.get("extmapAllowMixed")),
        "audio_extensions": audio_extensions,
        "video_extensions": video_extensions,
    }


def _sdp_select_capabilities(ortc):
    capabilities = ortc.get("rtpCapabilities") or {}
    for key in ("sendrecv", "recv", "send"):
        block = capabilities.get(key)
        if block:
            return block
    return capabilities


def _sdp_fingerprint_line(dtls):
    for item in dtls.get("fingerprints", []):
        value = item.get("fingerprint")
        if value:
            algorithm = (
                item.get("hashFunction") or item.get("algorithm") or "sha-256")
            return "%s %s" % (algorithm, value)
    raise RuntimeError("Agora's answer carries no DTLS fingerprint.")


def _sdp_candidate_lines(candidates):
    lines = []
    for index, item in enumerate(candidates or []):
        address = item.get("ip") or item.get("address")
        port = item.get("port")
        if not address or not port:
            continue
        lines.append(
            "a=candidate:%s 1 %s %s %s %s typ %s" % (
                item.get("foundation", "agora%s" % index),
                item.get("protocol", "udp"),
                item.get("priority", 2103266323),
                address, port, item.get("type", "host"),
            )
        )
    return lines


def _sdp_answer_direction(offered):
    return {
        "sendonly": "recvonly",
        "recvonly": "sendonly",
        "sendrecv": "sendrecv",
    }.get(offered, "inactive")


def _sdp_codec_lines(codecs):
    lines = []
    for codec in codecs:
        payload_type = codec.get("payloadType")
        rtp_map = codec.get("rtpMap") or {}
        name = rtp_map.get("encodingName", "")
        clock_rate = rtp_map.get("clockRate", 90000)
        encoding = rtp_map.get("encodingParameters")
        suffix = "/%s" % encoding if encoding else ""
        lines.append(
            "a=rtpmap:%s %s/%s%s" % (
                payload_type, name, clock_rate, suffix))
        for feedback in codec.get("rtcpFeedbacks", []):
            parameter = feedback.get("parameter")
            tail = " %s" % parameter if parameter else ""
            lines.append(
                "a=rtcp-fb:%s %s%s" % (
                    payload_type, feedback.get("type"), tail))
        parameters = (codec.get("fmtp") or {}).get("parameters") or {}
        if parameters:
            config = ";".join(
                "%s=%s" % (key, value) for key, value in parameters.items())
            lines.append("a=fmtp:%s %s" % (payload_type, config))
    return lines


def _sdp_extension_lines(offered, accepted):
    offered_ids = {
        item.get("extensionName"): item.get("entry") for item in offered}
    return [
        "a=extmap:%s %s" % (offered_ids[name], name)
        for item in accepted
        if (name := item.get("extensionName")) in offered_ids
    ]


def _sdp_ssrc_lines(stream):
    if not stream:
        return []
    cname = stream.get("cname") or "agora"
    ssrc = stream.get("ssrc")
    rtx_ssrc = stream.get("rtx_ssrc")
    lines = [
        "a=msid:agora agora-video",
        "a=ssrc:%s cname:%s" % (ssrc, cname),
        "a=ssrc:%s msid:agora agora-video" % ssrc,
        "a=ssrc:%s mslabel:agora" % ssrc,
        "a=ssrc:%s label:agora-video" % ssrc,
    ]
    if rtx_ssrc is not None:
        lines.append("a=ssrc-group:FID %s %s" % (ssrc, rtx_ssrc))
        lines.append("a=ssrc:%s cname:%s" % (rtx_ssrc, cname))
    return lines


def _sdp_media_answer(media, index, capabilities, offer_info,
                      ice_ufrag, ice_pwd, fingerprint, candidates, stream):
    media_type = str(media.get("type", "video"))
    codecs = capabilities.get("%sCodecs" % media_type) or []
    accepted_extensions = (
        capabilities.get("%sExtensions" % media_type) or [])
    offered_extensions = (
        offer_info["audio_extensions"] if media_type == "audio"
        else offer_info["video_extensions"])
    direction = _sdp_answer_direction(
        str(media.get("direction", "sendrecv")))
    payload_types = [str(item.get("payloadType")) for item in codecs]
    if not payload_types:
        payload_types = str(media.get("payloads", "")).split()
        direction = "inactive"
    mid = str(media.get("mid", index))
    lines = [
        "m=%s 9 UDP/TLS/RTP/SAVPF %s" % (
            media_type, " ".join(payload_types)),
        "c=IN IP4 127.0.0.1",
        "a=rtcp:9 IN IP4 0.0.0.0",
        "a=ice-ufrag:%s" % ice_ufrag,
        "a=ice-pwd:%s" % ice_pwd,
        "a=ice-options:trickle",
        "a=fingerprint:%s" % fingerprint,
        "a=setup:active",
        "a=mid:%s" % mid,
    ]
    lines.extend(candidates)
    lines.extend(_sdp_extension_lines(
        offered_extensions, accepted_extensions))
    lines.extend(["a=%s" % direction, "a=rtcp-mux", "a=rtcp-rsize"])
    lines.extend(_sdp_codec_lines(codecs))
    if media_type == "video" and direction != "inactive":
        lines.extend(_sdp_ssrc_lines(stream))
    return lines


def _sdp_build_answer(ortc, offer_info, stream=None):
    ice = ortc.get("iceParameters") or {}
    capabilities = _sdp_select_capabilities(ortc)
    fingerprint = _sdp_fingerprint_line(ortc.get("dtlsParameters") or {})
    ice_ufrag = ice.get("iceUfrag") or uuid.uuid4().hex[:8]
    ice_pwd = ice.get("icePwd") or uuid.uuid4().hex
    media_sections = offer_info.get("media") or []
    if not media_sections:
        raise RuntimeError("The camera offer has nothing to answer.")
    lines = [
        "v=0",
        "o=- 0 0 IN IP4 127.0.0.1",
        "s=AgoraGateway",
        "t=0 0",
        "a=group:BUNDLE %s" % offer_info["bundle_mids"],
        "a=msid-semantic: WMS",
        "a=ice-lite",
    ]
    if offer_info["extmap_allow_mixed"]:
        lines.append("a=extmap-allow-mixed")
    candidates = _sdp_candidate_lines(ice.get("candidates") or [])
    for index, media in enumerate(media_sections):
        lines.extend(_sdp_media_answer(
            media, index, capabilities, offer_info,
            ice_ufrag, ice_pwd, fingerprint, candidates, stream))
    return "\r\n".join(lines) + "\r\n"


# --- gateway messages -------------------------------------------------------

def _agora_subscribe(uid, ssrc):
    return {
        "_id": _agora_id(),
        "_type": "subscribe",
        "_message": {
            "stream_id": uid,
            "stream_type": "video",
            "mode": AGORA_CHANNEL_MODE,
            "codec": AGORA_CHANNEL_CODEC,
            "p2p_id": 1,
            "twcc": True,
            "rtx": True,
            "extend": "",
            "ssrcId": ssrc,
        },
    }


def _agora_video_info(message):
    uid = _as_int(message.get("uid"))
    ssrc = _as_int(message.get("ssrcId"))
    if not uid or not ssrc:
        return None
    if message.get("video") is False:
        return None
    rtx = message.get("rtxSsrcId")
    return {
        "uid": uid,
        "ssrc": ssrc,
        "rtx_ssrc": _as_int(rtx) if rtx is not None else None,
        "cname": message.get("cname") or "",
    }


def _agora_find_video_streams(payload):
    found = []
    seen = set()

    def visit(node):
        if isinstance(node, dict):
            info = None
            looks_like_video = (
                node.get("video") is True
                or node.get("stream_type") == "video"
                or node.get("type") == "video"
                or node.get("codec") in ("h264", "h265")
                or node.get("rtxSsrcId") is not None
            )
            if looks_like_video:
                info = _agora_video_info(node)
            if info:
                key = (info["uid"], info["ssrc"])
                if key not in seen:
                    seen.add(key)
                    found.append(info)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(payload)
    return found


def _agora_merge_fingerprints(ortc, ap_response):
    dtls = ortc.setdefault("dtlsParameters", {})
    fingerprints = dtls.setdefault("fingerprints", [])
    seen = {
        str(item.get("fingerprint", "")).lower()
        for item in fingerprints if item.get("fingerprint")
    }
    for address in ap_response.get("addresses", []):
        value = address.get("fingerprint")
        if not value:
            continue
        algorithm, _, fingerprint = value.partition(" ")
        if not fingerprint:
            algorithm, fingerprint = "sha-256", value
        if fingerprint.lower() in seen:
            continue
        fingerprints.append({
            "hashFunction": algorithm or "sha-256",
            "fingerprint": fingerprint,
        })
        seen.add(fingerprint.lower())


def _agora_join_message(credentials, ap_response, edge, ortc, session_id):
    ap_payload = {
        "code": ap_response["code"],
        "server_ts": ap_response["server_ts"],
        "uid": ap_response["uid"],
        "cid": ap_response["cid"],
        "cname": ap_response["cname"],
        "detail": ap_response["detail"],
        "flag": ap_response["flag"],
        "opid": ap_response["opid"],
        "cert": ap_response["ticket"],
        "ticket": ap_response["ticket"],
    }
    if edge.get("ticket"):
        ap_payload["ticket"] = edge["ticket"]
    body = {
        "p2p_id": 1,
        "session_id": session_id,
        "app_id": credentials.appid,
        "channel_key": credentials.rtc_token,
        "channel_name": credentials.channel,
        "sdk_version": AGORA_SDK_VERSION,
        "browser": AGORA_BROWSER_UA,
        "process_id": "process-%s" % uuid.uuid4().hex[:16],
        "mode": AGORA_CHANNEL_MODE,
        "codec": AGORA_CHANNEL_CODEC,
        "role": AGORA_ROLE,
        "has_changed_gateway": False,
        "ap_response": ap_payload,
        "extend": "",
        "details": {},
        "features": {"rejoin": True},
        "attributes": {
            "userAttributes": {
                "enableAudioMetadata": False,
                "enableAudioPts": False,
                "enablePublishedUserList": True,
                "maxSubscription": 50,
                "enableUserLicenseCheck": True,
                "enableRTX": True,
                "enableInstantVideo": False,
                "enableDataStream2": False,
                "enableAutFeedback": True,
                "enableUserAutoRebalanceCheck": True,
                "enableXR": True,
                "enableLossbasedBwe": True,
                "enableAutCC": True,
                "enablePreallocPC": False,
                "enablePubTWCC": False,
                "enableSubTWCC": True,
                "enablePubRTX": True,
                "enableSubRTX": True,
            },
        },
        "join_ts": int(_now() * 1000),
        "ortc": ortc,
    }
    if credentials.is_encrypted:
        body["aes_mode"] = credentials.web_encryption_mode
        body["aes_secret"] = _agora_wrap_key(credentials.encryption_key)
        body["aes_encrypt"] = True
        if credentials.encryption_kdf_salt:
            body["aes_salt"] = _agora_validate_salt(
                credentials.encryption_kdf_salt)
    return {
        "_id": _agora_id(),
        "_type": "join_v3",
        "_message": body,
    }


def _agora_describe(response):
    message = response.get("_message")
    if isinstance(message, dict):
        code = message.get("code") or message.get("error_code")
        reason = (
            message.get("reason") or message.get("error_str")
            or message.get("error"))
        if code == 2028:
            return "code 2028 (ILLEGAL_AES_PASSWORD)"
        if code is not None or reason is not None:
            return "code %s: %s" % (code, reason)
    return "result=%s" % response.get("_result")


class AgoraSession(threading.Thread):
    """Broker one browser camera session through Agora's signaling gateway.

    The dashboard owns the websocket; this thread owns the protocol. Frames
    from the page arrive on ``frames`` and messages back to the page are
    posted with ``post_message``. Keeping the socket in the browser is what
    avoids needing a per-session permission for the dynamic edge host.
    """

    def __init__(self, page, credentials, offer_sdp, generation):
        threading.Thread.__init__(
            self, name="anycubic-agora", daemon=True)
        self.page = page
        self.credentials = credentials
        self.offer_sdp = offer_sdp
        self.generation = generation
        self.frames = queue.Queue()
        self.closed = False
        self.streams = {}
        self.answer_sent = False

    # -- messaging ---------------------------------------------------------

    def feed(self, data):
        if not self.closed:
            self.frames.put(data)

    def stop(self):
        self.closed = True
        self.frames.put(None)

    def _post(self, payload):
        # A stop or a reconnect bumps the generation; never let a worker from
        # a superseded session talk to the dashboard or close the new camera.
        if self.closed or self.generation != _webcam_generation:
            return
        try:
            self.page.post_message(payload)
        except Exception:
            pass

    def _send(self, message):
        self._post({
            "type": "webcam_agora_send",
            "message": json.dumps(message),
            "session": self.generation,
        })

    def _next(self, timeout):
        try:
            item = self.frames.get(timeout=max(0.05, timeout))
        except queue.Empty:
            return ""
        if item is None:
            self.closed = True
            return None
        return item

    def _parse(self, raw):
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    def _fail(self, message):
        if self.closed:
            return
        if self.generation != _webcam_generation:
            self.stop()
            return
        self._post({
            "type": "webcam",
            "state": "error",
            "error": message,
        })
        with STATE.lock:
            if STATE.camera_state in ("starting", "connecting", "live"):
                STATE.camera_state = "error"
                STATE.camera_error = message
                STATE.camera_started = 0.0
        try:
            camera_close(self.credentials.printer_id, timeout=10)
        except Exception:
            pass
        self.stop()

    # -- gateway events ----------------------------------------------------

    def _handle_event(self, payload):
        event = payload.get("_type")
        message = payload.get("_message") or {}
        if event == "on_add_video_stream":
            info = _agora_video_info(message)
            if info:
                key = (info["uid"], info["ssrc"])
                self.streams[key] = info
                self._send(_agora_subscribe(info["uid"], info["ssrc"]))
        elif event == "on_remove_video_stream":
            uid = _as_int(message.get("uid"))
            for key in list(self.streams):
                if key[0] == uid:
                    self.streams.pop(key, None)
        elif event == "on_crypt_error":
            self._fail(
                "Agora rejected the camera channel encryption: %s" % message)
        elif event == "on_p2p_lost":
            self._fail("Agora lost the camera media path.")
        elif event == "on_token_privilege_did_expire":
            self._fail("The camera token expired. Start the camera again.")
        elif event == "error":
            # The gateway emits non-fatal errors during normal reconnects.
            pass

    # -- lifecycle ---------------------------------------------------------

    def run(self):
        try:
            offer_info = _sdp_parse_offer(self.offer_sdp)
            ortc = _sdp_offer_to_ortc(offer_info["parsed"])
            ap_response = _agora_choose_server(self.credentials)
            if self.closed:
                return
            edge = ap_response["addresses"][0]
            session_id = uuid.uuid4().hex
            join = _agora_join_message(
                self.credentials, ap_response, edge, ortc, session_id)
            join_id = join["_id"]
            ws_url = "wss://%s.edge.agora.io:%s" % (
                edge["ip"].replace(".", "-"), edge["port"])
            self._post({
                "type": "webcam_agora_join",
                "ws_url": ws_url,
                "join": json.dumps(join),
                "session": self.generation,
            })

            # The browser forwards every gateway frame here. The first one
            # that carries our join id is the answer to the join.
            message = None
            deadline = time.monotonic() + AGORA_JOIN_TIMEOUT
            while not self.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        "Agora did not answer the camera join request.")
                raw = self._next(remaining)
                if raw is None:
                    return
                payload = self._parse(raw) if raw else None
                if not payload:
                    continue
                if payload.get("_id") == join_id:
                    if payload.get("_result") != "success":
                        raise RuntimeError(
                            "Agora rejected the camera join: %s"
                            % _agora_describe(payload))
                    message = payload.get("_message") or {}
                    break
                self._handle_event(payload)
            if self.closed:
                return

            reply_ortc = message.get("ortc") if message else None
            if not isinstance(reply_ortc, dict) or not reply_ortc:
                raise RuntimeError(
                    "Agora accepted the camera join but sent no media "
                    "parameters.")
            _agora_merge_fingerprints(reply_ortc, ap_response)
            self._send({
                "_id": _agora_id(),
                "_type": "set_client_role",
                "_message": {
                    "role": AGORA_ROLE,
                    "level": 0,
                    "client_ts": int(_now() * 1000),
                },
            })
            for info in _agora_find_video_streams(message):
                self.streams[(info["uid"], info["ssrc"])] = info
                self._send(_agora_subscribe(info["uid"], info["ssrc"]))

            # The remote SSRC must be in the first answer; the browser cannot
            # learn it later without a renegotiation the gateway does not
            # support. Wait briefly for the printer to start publishing.
            deadline = time.monotonic() + AGORA_STREAM_ANNOUNCE_TIMEOUT
            while (not self.streams and not self.closed
                   and time.monotonic() < deadline):
                raw = self._next(min(0.5, deadline - time.monotonic()))
                if raw is None:
                    return
                payload = self._parse(raw) if raw else None
                if payload:
                    self._handle_event(payload)
            if self.closed:
                return

            stream = next(iter(self.streams.values()), None)
            answer = _sdp_build_answer(reply_ortc, offer_info, stream)
            self.answer_sent = True
            self._post({
                "type": "webcam_agora_answer",
                "sdp": answer,
                "session": self.generation,
            })

            while not self.closed:
                raw = self._next(1.0)
                if raw is None:
                    return
                payload = self._parse(raw) if raw else None
                if payload:
                    self._handle_event(payload)
        except Exception as exc:
            self._fail("Agora camera failed: %s" % exc)


class PluginState:
    def __init__(self):
        self.lock = threading.RLock()
        self.pc_id = uuid.uuid4().hex.upper()
        self.workbench_token = ""
        self.token_exp = 0
        self.email = ""
        self.printer = None
        self.failed_token_sha = ""
        self.rs256_token = ""
        self._last_relogin_attempt = 0.0
        self.status_payload = None
        self.print_payload = None
        self.mqtt_printer_id = None
        self.project = None          # active cloud project (id + pause state)
        self.project_ts = 0.0
        self.project_error = ""
        self.mqtt_service = None
        self.monitoring = False
        self.mqtt_connected = False
        self.mqtt_error = ""
        self.last_message_ts = 0.0
        self.camera_state = "idle"   # idle | starting | connecting | live | error
        self.camera_error = ""
        self.camera_started = 0.0
        self.video_payload = None
        self.video_ts = 0.0
        self.notice = ""
        self.notice_error = False
        self.notice_persistent = False
        self.recent_messages = []
        self.watch_dir = DEFAULT_WATCH_DIR
        self.bridge_api_key = ""
        self.upload = None
        self.pending_print = None
        self._state_mtime = 0
        self._load()

    # ---- persistence -------------------------------------------------------

    @staticmethod
    def _state_file_mtime() -> int:
        try:
            return os.stat(_state_path()).st_mtime_ns
        except OSError:
            return 0

    def _load(self):
        try:
            with open(_state_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            self._state_mtime = self._state_file_mtime()
            return
        if not isinstance(data, dict):
            self._state_mtime = self._state_file_mtime()
            return
        self.pc_id = data.get("pc_id") or self.pc_id
        self.workbench_token = data.get("workbench_token") or ""
        self.token_exp = int(data.get("token_exp") or 0)
        self.email = data.get("email") or ""
        self.printer = data.get("printer") if isinstance(data.get("printer"), dict) else None
        self.failed_token_sha = data.get("failed_token_sha") or ""
        self.rs256_token = data.get("rs256_token") or ""
        self._last_relogin_attempt = float(data.get("_last_relogin_attempt") or 0.0)
        self.watch_dir = data.get("watch_dir") or DEFAULT_WATCH_DIR
        self.bridge_api_key = data.get("bridge_api_key") or ""
        self._state_mtime = self._state_file_mtime()

    def reload_if_changed(self) -> bool:
        """Pick up a state.json rewritten by another process (CLI sign-in, reinstall)."""
        mtime = self._state_file_mtime()
        with self.lock:
            if mtime == self._state_mtime:
                return False
            self._load()
        return True

    def save(self):
        with self.lock:
            data = {
                "pc_id": self.pc_id,
                "workbench_token": self.workbench_token,
                "token_exp": self.token_exp,
                "email": self.email,
                "printer": self.printer,
                "failed_token_sha": self.failed_token_sha,
                "rs256_token": self.rs256_token,
                "_last_relogin_attempt": self._last_relogin_attempt,
                "watch_dir": self.watch_dir,
                "bridge_api_key": self.bridge_api_key,
            }
        spath = _state_path()
        tmp = spath + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, spath)
            self._state_mtime = self._state_file_mtime()
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass

    # ---- auth --------------------------------------------------------------

    def is_logged_in(self) -> bool:
        with self.lock:
            return bool(self.workbench_token) and (self.token_exp == 0 or _now() < self.token_exp - 60)

    def set_notice(self, text: str, error: bool = False, persistent: bool = False):
        with self.lock:
            self.notice = text or ""
            self.notice_error = bool(error)
            self.notice_persistent = bool(persistent)

    def take_notice(self):
        with self.lock:
            text, err, persistent = self.notice, self.notice_error, self.notice_persistent
            if not persistent:
                self.notice, self.notice_error, self.notice_persistent = "", False, False
        return text, err, persistent

    # ---- pending print confirmation ----------------------------------------

    def set_pending_print(self, payload):
        with self.lock:
            self.pending_print = dict(payload) if isinstance(payload, dict) else None

    def get_pending_print(self):
        with self.lock:
            return dict(self.pending_print) if isinstance(self.pending_print, dict) else None

    def clear_pending_print(self):
        with self.lock:
            self.pending_print = None

    def claim_pending_popup(self):
        with self.lock:
            if isinstance(self.pending_print, dict) and self.pending_print.get("popup_pending"):
                self.pending_print["popup_pending"] = False
                return dict(self.pending_print)
            return None

    # ---- upload progress ---------------------------------------------------

    def set_upload(self, value):
        with self.lock:
            self.upload = dict(value) if isinstance(value, dict) else None

    def patch_upload(self, **fields):
        with self.lock:
            upload = dict(self.upload or {})
            upload.update(fields)
            if fields.get("done") and not upload.get("done_ts"):
                upload["done_ts"] = _now()
            self.upload = upload
            return dict(upload)

    def upload_active(self) -> bool:
        with self.lock:
            upload = self.upload or {}
        return bool(upload) and not upload.get("done")


STATE = PluginState()


# ============================================================================
# Auth / cloud API
# ============================================================================

def login_with_rs256(rs256_token: str):
    """Exchange an RS256 access token for a workbench token. Returns (ok, message)."""
    global _projects_ts

    token = _extract_access_token(rs256_token)
    if not token or token.count(".") != 2:
        return False, "That does not look like a JWT. Paste the RS256 access token from the Anycubic Slicer Next logs."

    try:
        resp = _http_json(
            "POST",
            LOGIN_PATH,
            {"device_type": DEVICE_TYPE, "access_token": token, "pc_id": STATE.pc_id},
            _relogin=True,
        )
    except Exception as exc:
        return False, "Login request failed: %s" % exc

    if resp.get("code") != 1:
        with STATE.lock:
            STATE.failed_token_sha = _sha256(token)
        code = resp.get("code")
        msg = resp.get("msg") or ""
        if code == 0 and "user info" in msg.lower():
            return False, "Login failed: your token has expired. Open Anycubic Slicer Next, sign in, then click Sign In here (the plugin auto-detects the fresh token from logs)."
        return False, "Login rejected (code %s): %s" % (code, msg)

    data = resp.get("data") or {}
    workbench = data.get("token") or ""
    if not workbench:
        return False, "Login succeeded but no token was returned."

    email = ""
    user = data.get("user") or {}
    if isinstance(user, dict):
        email = user.get("user_email") or ""
    if not email:
        email = _jwt_payload(token).get("email") or ""

    with STATE.lock:
        STATE.workbench_token = workbench
        STATE.token_exp = _jwt_exp(workbench) or int(_now() + 86400)
        STATE.email = email or STATE.email
        STATE.rs256_token = token
        STATE.failed_token_sha = ""
        STATE.project = None
        STATE.project_ts = 0.0
        STATE.project_error = ""
    with _projects_lock:
        _projects_ts = 0.0
    global _wb_prefs_dirty_for_config
    _wb_prefs_dirty_for_config = True
    STATE.save()
    return True, "Signed in as %s" % (STATE.email or "your Anycubic account")


def get_printers():
    """Return the account's FDM printers."""
    with STATE.lock:
        token = STATE.workbench_token
    if not token:
        raise RuntimeError("Not signed in.")

    body = {
        "page": 1, "limit": 1000, "is_farm": 0, "query_status": 0,
        "printer_id": 0, "machine_type": 0, "bulk_id": 0, "query_project": 0,
        "sort_by": 0, "type": "FDM", "label_name": None,
        "printer_ids": [],
        "ams_info": {"use_ams": False, "padding2": 0, "padding1": 0,
                     "padding": 0, "ams_box_mapping": []},
    }
    resp = _http_json("POST", PRINTERS_PATH, body, token=token)
    if resp.get("code") != 1:
        raise RuntimeError("getPrinters failed (code %s): %s" % (resp.get("code"), resp.get("msg")))
    data = resp.get("data")
    return data if isinstance(data, list) else []


def get_projects(limit=40):
    """Return the account's newest print tasks (cloud project records)."""
    with STATE.lock:
        token = STATE.workbench_token
    if not token:
        raise RuntimeError("Not signed in.")

    query = "%s?page=1&limit=%d" % (PROJECTS_PATH, max(1, int(limit)))
    resp = _http_json("GET", query, None, token=token)
    if resp.get("code") != 1:
        raise RuntimeError("getProjects failed (code %s): %s" % (resp.get("code"), resp.get("msg")))
    data = resp.get("data")
    return data if isinstance(data, list) else []


def _project_status(project):
    return _as_int(project.get("print_status")) if isinstance(project, dict) else None


def _project_active(project):
    st = _project_status(project)
    if st is None:
        return False
    if st in (2, 3):
        return False
    return st >= 0


def _project_paused(project):
    """A paused job keeps print_status=1 and sets pause to a non-zero value."""
    if not _project_active(project):
        return False
    return _as_int(project.get("pause")) not in (None, 0)


def _project_settings(project):
    """The project's ``settings`` field is a JSON string with layer details."""
    raw = project.get("settings") if isinstance(project, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            value = json.loads(raw)
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _project_for_printer(project, printer_id):
    pid = _as_int(project.get("printer_id")) if isinstance(project, dict) else None
    wanted = _as_int(printer_id)
    return pid is not None and wanted is not None and pid == wanted


def find_active_project(projects, printer_id):
    """Newest active project for ``printer_id``, or None."""
    for project in projects or []:
        if _project_for_printer(project, printer_id) and _project_active(project):
            return project
    return None


def select_printer(printer: dict):
    global _projects_ts, _wb_mqtt_temp, _wb_mqtt_temp_ts, _wb_mqtt_fan, _wb_mqtt_light, _wb_mqtt_mcb
    global _wb_last_started_name

    if not isinstance(printer, dict):
        return
    keep = {}
    for key in ("id", "key", "machine_type", "name", "model", "device_status",
                "is_printing", "machine_mac", "version", "parameter",
                "last_update_time", "reason", "ready_status",
                "multi_color_box", "color", "description",
                "print_totaltime", "print_count", "material_used",
                "hotbed_settings", "hardware_settings"):
        if key in printer:
            keep[key] = printer[key]
    with STATE.lock:
        old_id = (STATE.printer or {}).get("id")
        new_id = keep.get("id")
        changed = (old_id is None) != (new_id is None) or (str(old_id) != str(new_id))
        STATE.printer = keep
        if changed:
            STATE.project = None
            STATE.project_ts = 0.0
            STATE.project_error = ""
            STATE.status_payload = None
            STATE.print_payload = None
            STATE.last_message_ts = 0.0
            STATE.mqtt_connected = False
            STATE.mqtt_printer_id = None
            _wb_mqtt_temp = None
            _wb_mqtt_temp_ts = 0.0
            _wb_mqtt_fan = None
            _wb_mqtt_light = None
            _wb_mqtt_mcb = None
            _wb_last_started_name = ""
            _wb_slot_overrides.clear()
            _clear_wb_stages()
    with _projects_lock:
        if changed:
            _projects_ts = 0.0
    if changed:
        global _wb_prefs_dirty_for_config
        _wb_prefs_dirty_for_config = True
    STATE.save()


# The cloud's getPrinters record is the only source of the online/offline flag,
# and it is a snapshot: cached at login it would keep saying "offline" forever
# after the printer comes back. Re-fetch it in the background, at most every
# two minutes, so the dashboard and the MQTT badge agree.
REFRESH_INTERVAL = 15.0
_refresh_lock = threading.Lock()
_refresh_ts = 0.0
_refresh_thread = None


def refresh_printer(force: bool = False):
    global _refresh_ts, _refresh_thread

    with STATE.lock:
        printer = dict(STATE.printer or {})
        logged_in = STATE.is_logged_in()
    if not logged_in or not printer.get("id"):
        return

    now = _now()
    with _refresh_lock:
        if not force and (now - _refresh_ts) < REFRESH_INTERVAL:
            return
        if _refresh_thread is not None and _refresh_thread.is_alive():
            return
        _refresh_ts = now

        def worker():
            try:
                wanted = printer.get("id")
                for item in get_printers():
                    if item.get("id") is not None and wanted is not None and str(item.get("id")) == str(wanted):
                        select_printer(item)
                        return
            except Exception:
                pass

        _refresh_thread = threading.Thread(
            target=worker, name="anycubic-refresh", daemon=True)
        _refresh_thread.start()


# Active-project state is only needed for the control buttons. It is cached so
# build_status() never performs network I/O on the UI thread, and refreshed on
# a background thread at most every PROJECT_REFRESH_INTERVAL seconds.
_projects_lock = threading.Lock()
_projects_ts = 0.0
_projects_thread = None


def refresh_project(force: bool = False):
    global _projects_ts, _projects_thread

    with STATE.lock:
        printer = dict(STATE.printer or {})
        logged_in = STATE.is_logged_in()
    printer_id = printer.get("id")
    if not logged_in or not printer_id:
        with STATE.lock:
            STATE.project = None
            STATE.project_ts = 0.0
            STATE.project_error = ""
        return

    now = _now()
    with _projects_lock:
        if not force and (now - _projects_ts) < PROJECT_REFRESH_INTERVAL:
            return
        if _projects_thread is not None and _projects_thread.is_alive():
            return
        _projects_ts = now

        def worker():
            try:
                projects = get_projects()
            except Exception as exc:
                with STATE.lock:
                    STATE.project_error = str(exc)
                return
            with STATE.lock:
                wanted = (STATE.printer or {}).get("id")
            active = find_active_project(projects, wanted)
            with STATE.lock:
                STATE.project = dict(active) if active else None
                STATE.project_ts = _now()
                STATE.project_error = ""

        _projects_thread = threading.Thread(
            target=worker, name="anycubic-project", daemon=True)
        _projects_thread.start()


# ============================================================================
# MQTT service
# ============================================================================

# ============================================================================
# Live print / filament stage tracking (official printStartStatus & workReportStatus)
# ============================================================================

_WB_STAGE_SPECS = {
    # Generic print_status (1..14)
    "printing": (1, "Imprimindo", "ok"),
    "completed": (2, "Concluída", "ok"),
    "finished": (2, "Concluída", "ok"),
    "failed": (3, "Falhou / Parada", "err"),
    "downloading": (4, "Baixando arquivo", "warn"),
    "checking": (5, "Verificando arquivo", "warn"),
    "preheating": (6, "Pré-aquecendo", "warn"),
    "slicing": (7, "Fatiando", "warn"),
    "auto_leveling": (9, "Nivelando mesa", "warn"),
    "vibrating": (10, "Compensando vibração", "warn"),
    "flow_calibrating": (11, "Calibrando fluxo", "warn"),
    "drying": (12, "Secando filamento", "warn"),
    "drying_in_progress": (12, "Secando filamento", "warn"),
    "fod": (13, "Detectando objetos", "warn"),
    "foreign_object_detection": (13, "Detectando objetos", "warn"),
    "waiting": (14, "Aguardando confirmação", "warn"),
    "wb2_status_waiting": (14, "Aguardando confirmação", "warn"),
    # Detailed stages (16..31)
    "hotbed_heating": (16, "Aquecendo mesa", "warn"),
    "hotbed_cooling": (17, "Resfriando mesa", "warn"),
    "hotbed_cooling_off": (18, "Resfriando mesa", "warn"),
    "nozzle_heating": (19, "Aquecendo bocal", "warn"),
    "nozzle_cooling": (20, "Resfriando bocal", "warn"),
    "nozzle_cooling_off": (21, "Resfriando bocal", "warn"),
    "ace_filament_feeding": (22, "Alimentando filamento", "warn"),
    "extfilbox_filament_feeding": (23, "Alimentando filamento", "warn"),
    "filament_cutting": (24, "Cortando filamento", "warn"),
    "ace_filament_unfeeding": (25, "Retraindo filamento", "warn"),
    "extfilbox_filament_unfeeding": (26, "Retraindo filamento", "warn"),
    "nozzle_purging": (27, "Purgando bocal", "warn"),
    "auto_refill": (28, "Recarga automática", "warn"),
    "frequency_sweeping": (29, "Varredura de ressonância", "warn"),
    "nozzle_wiping": (30, "Limpando bocal", "warn"),
    "z_offset_calibrating": (31, "Calibrando offset Z", "warn"),
    # WorkReport range fallbacks & control lifecycle
    "wb2_status_exposing": (5, "Expondo camada", "warn"),
    "wb2_status_filament_motion": (8, "Movendo filamento", "warn"),
    "wb2_status_axis_move": (8, "Movendo eixos", "warn"),
    "wb2_status_residue_clean": (5, "Limpando resíduos", "warn"),
    "wb2_status_z_compensation": (5, "Compensando eixo Z", "warn"),
    "pausing": (None, "Pausando...", "warn"),
    "paused": (None, "Pausada", "warn"),
    "resuming": (None, "Retomando...", "warn"),
    "stopping": (None, "Parando...", "warn"),
}

_WB_STAGE_KEY_BY_CODE = {
    1: "printing",
    2: "completed",
    3: "failed",
    4: "downloading",
    5: "checking",
    6: "preheating",
    7: "slicing",
    9: "auto_leveling",
    10: "vibrating",
    11: "flow_calibrating",
    12: "drying",
    13: "fod",
    14: "waiting",
    16: "hotbed_heating",
    17: "hotbed_cooling",
    18: "hotbed_cooling_off",
    19: "nozzle_heating",
    20: "nozzle_cooling",
    21: "nozzle_cooling_off",
    22: "ace_filament_feeding",
    23: "extfilbox_filament_feeding",
    24: "filament_cutting",
    25: "ace_filament_unfeeding",
    26: "extfilbox_filament_unfeeding",
    27: "nozzle_purging",
    28: "auto_refill",
    29: "frequency_sweeping",
    30: "nozzle_wiping",
    31: "z_offset_calibrating",
}

_wb_stage_current = None   # dict: {key, label, cls, code, params, ts, source}
_wb_stage_history = []     # list of recent dicts: [{key, label, cls, time_str, ts}]
_wb_last_layer_seen = None
_wb_last_progress_seen = None


def _clear_wb_stages():
    global _wb_stage_current, _wb_stage_history, _wb_last_layer_seen, _wb_last_progress_seen
    _wb_stage_current = None
    _wb_stage_history = []
    _wb_last_layer_seen = None
    _wb_last_progress_seen = None


def _format_wb_stage_label(key: str, params: dict = None) -> tuple:
    params = params or {}
    spec = _WB_STAGE_SPECS.get(key)
    if not spec:
        return (key or "Em andamento", "warn")
    _, base_label, cls = spec

    # Channel / unit formatting for feeding & retracting
    ch = _as_int(params.get("channel_no"))
    unit = _as_int(params.get("unit_no"))
    if key in ("ace_filament_feeding", "extfilbox_filament_feeding"):
        if ch is not None and ch > 0:
            if key == "ace_filament_feeding" and unit is not None and unit > 0:
                return (f"Alimentando ACE {unit} · Canal {ch}", cls)
            return (f"Alimentando canal {ch}", cls)
        return ("Alimentando filamento", cls)
    if key in ("ace_filament_unfeeding", "extfilbox_filament_unfeeding"):
        if ch is not None and ch > 0:
            if key == "ace_filament_unfeeding" and unit is not None and unit > 0:
                return (f"Retraindo ACE {unit} · Canal {ch}", cls)
            return (f"Retraindo canal {ch}", cls)
        return ("Retraindo filamento", cls)

    # Target temperature formatting for heating/cooling
    t = _as_float(params.get("target_temp"))
    if key in ("hotbed_heating", "hotbed_cooling", "nozzle_heating", "nozzle_cooling"):
        if t is not None and t > 0:
            return (f"{base_label} ({int(round(t))}°C)", cls)
        return (base_label, cls)

    # Drying formatting
    if key in ("drying", "drying_in_progress"):
        dt = _as_float(params.get("dry_temp"))
        if dt is not None and dt > 0:
            return (f"Secando filamento ({int(round(dt))}°C)", cls)
        return (base_label, cls)

    return (base_label, cls)


def _extract_stage_params(data: dict, key: str = "") -> dict:
    if not isinstance(data, dict):
        return {}
    out = {}
    for k in ("target_temp", "unit_no", "channel_no", "dry_remain_time", "dry_temp", "dry_duration", "dry_mode"):
        v = data.get(k)
        if v is not None and v != "":
            out[k] = v
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    if "target_temp" not in out:
        if key in ("hotbed_heating", "hotbed_cooling") and settings.get("target_hotbed_temp") is not None:
            out["target_temp"] = settings.get("target_hotbed_temp")
        elif key in ("nozzle_heating", "nozzle_cooling") and settings.get("target_nozzle_temp") is not None:
            out["target_temp"] = settings.get("target_nozzle_temp")
    return out


def _resolve_stage_from_code(code, data: dict = None):
    c = _as_int(code)
    if c is None:
        return None
    key = _WB_STAGE_KEY_BY_CODE.get(c)
    if not key:
        return None
    params = _extract_stage_params(data or {}, key)
    label, cls = _format_wb_stage_label(key, params)
    return {"key": key, "label": label, "cls": cls, "code": c, "params": params}


def _resolve_stage_from_key(raw_key, data: dict = None):
    if not raw_key:
        return None
    k = str(raw_key).strip().lower()
    if k in ("", "updated", "ok", "success", "done", "resumed", "free", "idle", "ready"):
        return None
    # Direct official key match
    if k in _WB_STAGE_SPECS:
        code = _WB_STAGE_SPECS[k][0]
        params = _extract_stage_params(data or {}, k)
        label, cls = _format_wb_stage_label(k, params)
        return {"key": k, "label": label, "cls": cls, "code": code, "params": params}
    # Numeric code passed as string
    c = _as_int(k)
    if c is not None:
        return _resolve_stage_from_code(c, data)
    # Heuristic fallback for firmware variants
    if k in ("busy", "print"):
        return {"key": "printing", "label": "Imprimindo", "cls": "ok", "code": 1, "params": {}}
    if "purg" in k or "flush" in k:
        return {"key": "nozzle_purging", "label": "Purgando bocal", "cls": "warn", "code": 27, "params": {}}
    if "wip" in k or "clean" in k:
        return {"key": "nozzle_wiping", "label": "Limpando bocal", "cls": "warn", "code": 30, "params": {}}
    if "cut" in k:
        return {"key": "filament_cutting", "label": "Cortando filamento", "cls": "warn", "code": 24, "params": {}}
    if "unfeed" in k or "retract" in k or "unload" in k:
        params = _extract_stage_params(data or {}, "extfilbox_filament_unfeeding")
        label, cls = _format_wb_stage_label("extfilbox_filament_unfeeding", params)
        return {"key": "extfilbox_filament_unfeeding", "label": label, "cls": cls, "code": 26, "params": params}
    if "feed" in k or "load" in k:
        params = _extract_stage_params(data or {}, "extfilbox_filament_feeding")
        label, cls = _format_wb_stage_label("extfilbox_filament_feeding", params)
        return {"key": "extfilbox_filament_feeding", "label": label, "cls": cls, "code": 23, "params": params}
    if "level" in k:
        return {"key": "auto_leveling", "label": "Nivelando mesa", "cls": "warn", "code": 9, "params": {}}
    if "preheat" in k:
        return {"key": "preheating", "label": "Pré-aquecendo", "cls": "warn", "code": 6, "params": {}}
    if "heat" in k:
        params = _extract_stage_params(data or {}, "nozzle_heating")
        label, cls = _format_wb_stage_label("nozzle_heating", params)
        return {"key": "nozzle_heating", "label": label, "cls": cls, "code": 19, "params": params}
    if "download" in k:
        return {"key": "downloading", "label": "Baixando arquivo", "cls": "warn", "code": 4, "params": {}}
    if "calib" in k:
        return {"key": "flow_calibrating", "label": "Calibrando fluxo", "cls": "warn", "code": 11, "params": {}}
    return None


def _resolve_work_report_stage(action_type, work_status, data: dict = None):
    """Exact port of official workReportStatus.js -> resolveWorkReportStatusMeta()."""
    data = data if isinstance(data, dict) else {}
    ws = _as_int(work_status)
    if ws is not None and ws != 1:
        return None
    ps = _as_int(data.get("print_status"))
    at = _as_int(action_type)
    explicit = ps if (ps is not None and ps in _WB_STAGE_KEY_BY_CODE and ps >= 16) else at
    if explicit is not None and explicit in _WB_STAGE_KEY_BY_CODE and explicit >= 16:
        return _resolve_stage_from_code(explicit, data)
    if at is not None:
        if 1 <= at <= 20:
            return {"key": "printing", "label": "Imprimindo", "cls": "ok", "code": 1, "params": {}}
        if 21 <= at <= 40:
            return {"key": "auto_leveling", "label": "Nivelando mesa", "cls": "warn", "code": 9, "params": {}}
        if 41 <= at <= 60:
            return {"key": "wb2_status_exposing", "label": "Expondo camada", "cls": "warn", "code": 5, "params": {}}
        if 61 <= at <= 80:
            return {"key": "wb2_status_filament_motion", "label": "Movendo filamento", "cls": "warn", "code": 8, "params": {}}
        if 81 <= at <= 100:
            return {"key": "wb2_status_axis_move", "label": "Movendo eixos", "cls": "warn", "code": 8, "params": {}}
        if 101 <= at <= 120:
            return {"key": "wb2_status_residue_clean", "label": "Limpando resíduos", "cls": "warn", "code": 5, "params": {}}
        if 121 <= at <= 140:
            return {"key": "wb2_status_z_compensation", "label": "Compensando eixo Z", "cls": "warn", "code": 5, "params": {}}
        if 141 <= at <= 160:
            return {"key": "preheating", "label": "Pré-aquecendo", "cls": "warn", "code": 6, "params": {}}
    if ps is not None and ps in _WB_STAGE_KEY_BY_CODE:
        return _resolve_stage_from_code(ps, data)
    return None


def _record_wb_stage(stage: dict, source: str = "mqtt"):
    """Update live stage and append unique transitions to the recent timeline."""
    global _wb_stage_current, _wb_stage_history
    if not isinstance(stage, dict) or not stage.get("key"):
        return
    now_ts = _now()
    entry = {
        "key": stage["key"],
        "label": stage.get("label") or stage["key"],
        "cls": stage.get("cls") or "warn",
        "code": stage.get("code"),
        "params": dict(stage.get("params") or {}),
        "ts": now_ts,
        "source": source,
    }
    _wb_stage_current = entry
    time_str = time.strftime("%H:%M:%S", time.localtime(now_ts))
    hist_item = {
        "key": entry["key"],
        "label": entry["label"],
        "cls": entry["cls"],
        "time": time_str,
        "ts": round(now_ts, 1),
    }
    if _wb_stage_history and _wb_stage_history[-1].get("key") == hist_item["key"]:
        # Refresh label (e.g., target_temp or channel_no filled in) without duplicating step
        _wb_stage_history[-1] = hist_item
    else:
        _wb_stage_history.append(hist_item)
        if len(_wb_stage_history) > 6:
            del _wb_stage_history[:-6]


def _extract_mcb_feed_stage(payload):
    """Extract active feed/unfeed stage from multiColorBox/report feed_status if present."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    boxes = data.get("multi_color_box") if isinstance(data, dict) else None
    if not isinstance(boxes, list):
        return None
    for box in boxes:
        if not isinstance(box, dict):
            continue
        fs = box.get("feed_status")
        if not isinstance(fs, dict):
            continue
        raw_st = str(fs.get("status") or fs.get("state") or fs.get("action") or "").strip().lower()
        ch = _as_int(fs.get("channel_no"))
        if ch is None:
            idx = _as_int(fs.get("index"))
            if idx is not None and idx >= 0:
                ch = idx + 1
        params = {"channel_no": ch} if (ch is not None and ch > 0) else {}
        if any(w in raw_st for w in ("unfeed", "retract", "unload")):
            label, cls = _format_wb_stage_label("extfilbox_filament_unfeeding", params)
            return {"key": "extfilbox_filament_unfeeding", "label": label, "cls": cls, "code": 26, "params": params}
        if any(w in raw_st for w in ("feed", "load", "extrud")):
            label, cls = _format_wb_stage_label("extfilbox_filament_feeding", params)
            return {"key": "extfilbox_filament_feeding", "label": label, "cls": cls, "code": 23, "params": params}
        if "cut" in raw_st:
            return {"key": "filament_cutting", "label": "Cortando filamento", "cls": "warn", "code": 24, "params": {}}
        if "purg" in raw_st or "flush" in raw_st:
            return {"key": "nozzle_purging", "label": "Purgando bocal", "cls": "warn", "code": 27, "params": {}}
    return None


class MqttService:
    def __init__(self):
        self.lock = threading.Lock()
        self.client = None
        self.thread = None
        self.running = False
        self.error = ""
        self._printer_id = None

    # ---- auth helpers ------------------------------------------------------

    def _credentials(self, token: str, email: str):
        try:
            with open(BROKER_PUB_PATH, "rb") as fh:
                numbers = _rsa_numbers(fh.read())
        except OSError:
            # Hub-installed single-file plugins have no tls/ directory.
            numbers = _rsa_numbers(BROKER_PUB_PEM.encode("ascii"))
        password = base64.b64encode(_rsa_pkcs1v15_encrypt(
            numbers[0], numbers[1], token.encode("utf-8"))).decode("ascii")

        digest = hashlib.md5(token.encode("utf-8")).hexdigest()
        client_id = "pcf_" + digest
        user_md5 = hashlib.md5(
            ("pcf_" + digest + password + "pcf_" + digest).encode("utf-8")
        ).hexdigest()
        username = "user|pcf|%s|%s" % (email, user_md5)
        return client_id, username, password

    def _topic(self, printer: dict) -> str:
        machine_type = printer.get("machine_type", 20021)
        unionid = printer.get("key") or ""
        if not unionid:
            return ""
        return MQTT_SUB_TEMPLATE.format(machine_type=machine_type, unionid=unionid)

    def publish_video(self, action):
        """Ask the printer to start or stop pushing camera video.

        Returns ``(ok, msgid_or_error)``. This is the only MQTT write the
        plugin performs; everything else is monitoring.
        """
        action = str(action or "")
        if action not in ("startCapture", "stopCapture"):
            return False, "Unknown camera action: %s" % action
        with STATE.lock:
            printer = dict(STATE.printer or {})
            connected = STATE.mqtt_connected
        client = self.client
        if not self.running or not connected or client is None:
            return False, "MQTT is not connected. Start monitoring first."
        key = printer.get("key") or ""
        if not key:
            return False, "Select a printer first."
        topic = MQTT_VIDEO_TEMPLATE.format(
            machine_type=printer.get("machine_type", 20021), unionid=key)
        msgid = str(uuid.uuid4())
        payload = {
            "type": "video",
            "action": action,
            "timestamp": int(_now() * 1000),
            "msgid": msgid,
            "data": None,
        }
        try:
            info = client.publish(topic, json.dumps(payload), qos=1)
        except Exception as exc:
            return False, "Could not publish %s: %s" % (action, exc)
        rc = getattr(info, "rc", 0)
        if rc != 0:
            return False, "Could not publish %s (rc=%s)." % (action, rc)
        return True, msgid

    def publish_skip_query(self):
        """Query currently skipped objects on the active print via MQTT skip/query_obj."""
        with STATE.lock:
            printer = dict(STATE.printer or {})
            connected = STATE.mqtt_connected
        client = self.client
        if not self.running or not connected or client is None:
            return False, "MQTT is not connected."
        key = printer.get("key") or ""
        if not key:
            return False, "Select a printer first."
        topic = MQTT_SKIP_TEMPLATE.format(
            machine_type=printer.get("machine_type", 20021), unionid=key)
        msgid = str(uuid.uuid4())
        payload = {
            "type": "skip",
            "action": "query_obj",
            "timestamp": int(_now() * 1000),
            "msgid": msgid,
            "data": None,
        }
        try:
            info = client.publish(topic, json.dumps(payload), qos=1)
        except Exception as exc:
            return False, "Could not publish skip query: %s" % exc
        rc = getattr(info, "rc", 0)
        if rc != 0:
            return False, "Could not publish skip query (rc=%s)." % rc
        return True, msgid

    # ---- lifecycle ---------------------------------------------------------

    def start(self):
        with self.lock:
            if self.running:
                return True, "Monitoring already running."
            self.running = True
            self.error = ""
            self.thread = threading.Thread(target=self._run, name="anycubic-mqtt", daemon=True)
            self.thread.start()
        return True, "Connecting to Anycubic MQTT..."

    def stop(self):
        with self.lock:
            self.running = False
            client = self.client
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        with STATE.lock:
            if STATE.mqtt_service is self:
                STATE.monitoring = False
                STATE.mqtt_connected = False
        return True, "Monitoring stopped."

    def _run(self):
        try:
            with STATE.lock:
                token = STATE.workbench_token
                email = STATE.email or "user@example.com"
                printer = dict(STATE.printer or {})
            self._printer_id = printer.get("id")

            if not token or not printer or not printer.get("key"):
                raise RuntimeError("Sign in and select a printer before monitoring.")

            import paho.mqtt.client as mqtt

            client_id, username, password = self._credentials(token, email)

            try:
                client = mqtt.Client(
                    mqtt.CallbackAPIVersion.VERSION2,
                    client_id=client_id,
                    protocol=mqtt.MQTTv311,
                    clean_session=True,
                )
            except AttributeError:  # paho-mqtt 1.x
                client = mqtt.Client(client_id=client_id, protocol=mqtt.MQTTv311, clean_session=True)

            client.username_pw_set(username, password)
            client.on_connect = self._on_connect
            client.on_message = self._on_message
            client.on_disconnect = self._on_disconnect

            ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
            try:
                ctx.load_verify_locations(CA_PATH)
            except OSError:
                # Hub-installed single-file plugins have no tls/ directory.
                ctx.load_verify_locations(cadata=CA_PEM)
            # The broker certificate is signed with SHA1 (sha1WithRSAEncryption).
            # OpenSSL >= 1.1.1 omits SHA1 signature algorithms at its default
            # security level and the broker then answers with a fatal
            # handshake_failure alert. Lowering the level restores SHA1 in the
            # ClientHello. (LibreSSL sends SHA1 sigalgs by default, which is why
            # the macOS system Python connects without this.)
            try:
                ctx.set_ciphers("DEFAULT@SECLEVEL=0")
            except ssl.SSLError:
                pass
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            client.tls_set_context(ctx)

            with self.lock:
                self.client = client
            with STATE.lock:
                STATE.monitoring = True

            delay = MQTT_CONNECT_RETRY_MIN
            while self.running:
                try:
                    client.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
                    break
                except OSError as exc:
                    # The host's audit hook reports a pending permission as an
                    # OSError. Keep the worker alive so approving the prompt can
                    # complete the connection without another Start Monitoring.
                    with STATE.lock:
                        STATE.mqtt_error = (
                            "Waiting for network permission from OrcaSlicer: %s" % exc)
                    if not self.running:
                        break
                    time.sleep(delay)
                    delay = min(delay * 2.0, MQTT_CONNECT_RETRY_MAX)
            if not self.running:
                return
            client.loop_forever(retry_first_connection=True)
        except Exception as exc:
            with STATE.lock:
                if STATE.mqtt_service is self:
                    STATE.mqtt_error = str(exc)
                    STATE.monitoring = False
                    STATE.mqtt_connected = False
            with self.lock:
                self.running = False
        finally:
            with self.lock:
                self.client = None
            with STATE.lock:
                if STATE.mqtt_service is self:
                    STATE.monitoring = False
                    STATE.mqtt_connected = False

    # ---- paho callbacks ----------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        try:
            code = int(reason_code) if not isinstance(reason_code, int) else reason_code
        except Exception:
            code = 0
        if code == 0:
            with STATE.lock:
                if STATE.mqtt_service is not self or not self.running:
                    return
                STATE.mqtt_connected = True
                STATE.mqtt_printer_id = self._printer_id
                STATE.mqtt_error = ""
                printer = dict(STATE.printer or {})
            topic = self._topic(printer)
            if topic:
                client.subscribe(topic, qos=1)
        else:
            with STATE.lock:
                if STATE.mqtt_service is self:
                    STATE.mqtt_error = "MQTT connection refused (rc=%s)" % code

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        try:
            code = int(reason_code) if not isinstance(reason_code, int) else reason_code
        except Exception:
            code = 0
        with STATE.lock:
            if STATE.mqtt_service is not self:
                return
            STATE.mqtt_connected = False
            if code != 0 and self.running:
                STATE.mqtt_error = "MQTT disconnected (rc=%s), reconnecting..." % code

    def _on_message(self, client, userdata, msg):
        try:
            raw = msg.payload.decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = raw
            topic = msg.topic or ""
            with STATE.lock:
                if STATE.mqtt_service is not self or not self.running:
                    return
                cur_pid = (STATE.printer or {}).get("id")
                if self._printer_id is not None and cur_pid is not None and str(cur_pid) != str(self._printer_id):
                    return
                STATE.mqtt_printer_id = self._printer_id
                STATE.last_message_ts = _now()
                STATE.mqtt_error = ""
                STATE.recent_messages.append({
                    "topic": topic,
                    "bytes": len(msg.payload or b""),
                    "ts": round(_now(), 1),
                })
                del STATE.recent_messages[:-10]
                global _wb_mqtt_temp, _wb_mqtt_temp_ts, _wb_mqtt_fan, _wb_mqtt_light, _wb_mqtt_mcb, _wb_light_on, _wb_light_type, _wb_fan_pct
                global _wb_last_layer_seen, _wb_last_progress_seen, _wb_stage_current
                _stop_words = {"stop", "stopped", "stoped", "cancel", "cancelled", "canceled"}
                _idle_words = {"free", "idle", "ready"}
                _finish_words = {"complete", "completed", "finish", "finished"}
                _sub_action_words = (
                    "heat", "level", "flush", "purg", "clean", "wipe", "feed",
                    "retract", "load", "unload", "color", "filament", "material",
                    "calib", "check", "prepar", "cut", "switch", "extrud", "chang",
                )
                in_startup_grace = (_now() - _get_print_started_ts(self._printer_id)) < 90.0
                if "status/report" in topic:
                    STATE.status_payload = payload
                    p_act = str((payload.get("action") if isinstance(payload, dict) else "") or "").strip()
                    p_data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
                    # Official workReport carries exact continuous stage (action_type/status/channel_no/target_temp)
                    if p_act == "workReport" or (isinstance(p_data, dict) and ("action_type" in p_data or "print_status" in p_data)):
                        wr_stage = _resolve_work_report_stage(
                            p_data.get("action_type"),
                            p_data.get("status", 1),
                            p_data,
                        )
                        if wr_stage is not None:
                            _record_wb_stage(wr_stage, source="workReport")
                    st_val = _find([payload], ["state", "status", "print_status"])
                    st_low = str(st_val).strip().lower() if st_val is not None else ""
                    if st_low in _stop_words:
                        STATE.print_payload = None
                        STATE.project = None
                        _clear_print_started_ts(self._printer_id)
                        _clear_wb_stages()
                    elif (st_low in _idle_words or st_low in _finish_words) and not in_startup_grace:
                        # Do not wipe an active HTTP project on slow 5-min status heartbeats
                        if not _project_active(STATE.project):
                            STATE.print_payload = None
                            _clear_wb_stages()
                elif "print/report" in topic:
                    act_val = _find([payload], ["action"])
                    st_val = (payload.get("state") if isinstance(payload, dict) else None)
                    if st_val is None:
                        st_val = _find([payload], ["state", "print_status"])
                    p_data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
                    act_low = str(act_val).strip().lower() if act_val is not None else ""
                    st_low = str(st_val).strip().lower() if st_val is not None else ""
                    p_pct = _progress_percent([payload])
                    p_layer = _metric_int(_find([payload], ["curr_layer", "current_layer", "layer", "layer_num"]))
                    is_sub_action = any(w in act_low for w in _sub_action_words)
                    is_explicit_stop = (act_low in _stop_words) or (st_low in _stop_words)
                    # Only treat "finished"/"complete" as full job end when progress >= 99%
                    # (sub-routines like purge/heat/level emit state="finished" with p_pct=None!)
                    is_real_finish = (
                        (not is_sub_action)
                        and (act_low in _finish_words or st_low in _finish_words)
                        and (p_pct is not None and p_pct >= 99)
                    )
                    is_real_idle = (
                        (not is_sub_action)
                        and (not in_startup_grace)
                        and (st_low in _idle_words)
                        and (not _project_active(STATE.project))
                    )
                    if is_explicit_stop or is_real_finish or is_real_idle:
                        STATE.print_payload = None
                        _clear_wb_stages()
                        if is_explicit_stop or is_real_finish:
                            STATE.project = None
                            _clear_print_started_ts(self._printer_id)
                    else:
                        # Track live stage transitions continuously (official printStartStatus)
                        stage = None
                        if st_low == "resumed":
                            stage = {"key": "printing", "label": "Imprimindo", "cls": "ok", "code": 1, "params": {}}
                        elif st_low == "updated":
                            # print/update refreshes temps/fan/progress without changing stage key,
                            # but can enrich target_temp if currently heating/cooling
                            if _wb_stage_current and _wb_stage_current.get("key") in (
                                "hotbed_heating", "hotbed_cooling", "nozzle_heating", "nozzle_cooling"
                            ):
                                params = _extract_stage_params(p_data, _wb_stage_current["key"])
                                if params.get("target_temp") is not None:
                                    lbl, cls = _format_wb_stage_label(_wb_stage_current["key"], params)
                                    _record_wb_stage(
                                        {
                                            "key": _wb_stage_current["key"],
                                            "label": lbl,
                                            "cls": cls,
                                            "code": _wb_stage_current.get("code"),
                                            "params": params,
                                        },
                                        source="print/update",
                                    )
                        else:
                            stage = _resolve_stage_from_key(st_low, p_data)
                            if stage is None and isinstance(p_data, dict):
                                if p_data.get("action_type") is not None or p_data.get("print_status") is not None:
                                    stage = _resolve_work_report_stage(
                                        p_data.get("action_type"),
                                        p_data.get("status", 1),
                                        p_data,
                                    )
                        if stage is not None:
                            _record_wb_stage(stage, source="print/report")
                        else:
                            # Failsafe: if layer or progress actively advanced while stage was stuck
                            # on a transient preparation/purge step, transition back to printing.
                            layer_adv = (p_layer is not None and _wb_last_layer_seen is not None and p_layer > _wb_last_layer_seen)
                            pct_adv = (p_pct is not None and _wb_last_progress_seen is not None and p_pct > _wb_last_progress_seen and p_pct > 1)
                            if (layer_adv or pct_adv) and _wb_stage_current and _wb_stage_current.get("key") not in ("printing", "paused", "pausing", "stopping"):
                                if (_now() - float(_wb_stage_current.get("ts") or 0.0)) >= 12.0:
                                    _record_wb_stage(
                                        {"key": "printing", "label": "Imprimindo", "cls": "ok", "code": 1, "params": {}},
                                        source="progress",
                                    )
                        if p_layer is not None and p_layer > 0:
                            _wb_last_layer_seen = p_layer
                        if p_pct is not None and p_pct > 0:
                            _wb_last_progress_seen = p_pct

                        # Preserve last known job fields (progress/layer/filename/remain_time)
                        # across transient sub-events like color change / feeding / flushing / purging
                        _pct_keys = ("progress", "print_progress", "percent", "percentage", "rate")
                        if isinstance(payload, dict) and isinstance(STATE.print_payload, dict):
                            merged = dict(STATE.print_payload)
                            # Never let a sub-action "finished", "updated", or sub-action progress (e.g. download 100%)
                            # overwrite active print state or job progress
                            for pk, pv in payload.items():
                                if pk in ("state", "print_status") and str(pv or "").strip().lower() == "updated":
                                    continue
                                if pk in ("state", "print_status") and str(pv or "").strip().lower() in (_finish_words | _idle_words) and (p_pct is None or p_pct < 99):
                                    continue
                                if is_sub_action and pk in _pct_keys:
                                    continue
                                merged[pk] = pv
                            if isinstance(STATE.print_payload.get("data"), dict) and isinstance(payload.get("data"), dict):
                                mdata = dict(STATE.print_payload["data"])
                                for dk, dv in payload["data"].items():
                                    if dv is not None and dv != "":
                                        if dk in ("state", "print_status") and str(dv).strip().lower() == "updated":
                                            continue
                                        if dk in ("state", "print_status") and str(dv).strip().lower() in (_finish_words | _idle_words) and (p_pct is None or p_pct < 99):
                                            continue
                                        if is_sub_action and dk in _pct_keys:
                                            continue
                                        mdata[dk] = dv
                                merged["data"] = mdata
                            STATE.print_payload = merged
                        else:
                            STATE.print_payload = payload
                elif "video/report" in topic:
                    STATE.video_payload = payload
                    STATE.video_ts = _now()
                elif "tempature/report" in topic or "temperature/report" in topic or "temp/report" in topic:
                    _wb_mqtt_temp = payload
                    _wb_mqtt_temp_ts = _now()
                elif "fan/report" in topic:
                    _wb_mqtt_fan = payload
                    fv = _as_int(_find([payload], ["fan_speed_pct", "fan_speed"]))
                    if fv is not None:
                        _wb_fan_pct = fv
                elif "light/report" in topic:
                    _wb_mqtt_light = payload
                    lv = _as_int(_find([payload], ["status"]))
                    if lv is not None:
                        _wb_light_on = bool(lv)
                    lt_rep = _as_int(_find([payload], ["type"]))
                    if lt_rep is not None and lt_rep in (1, 2, 3):
                        _wb_light_type = lt_rep
                elif "multiColorBox/report" in topic:
                    _wb_mqtt_mcb = payload
                    mcb_stage = _extract_mcb_feed_stage(payload)
                    if mcb_stage is not None:
                        _record_wb_stage(mcb_stage, source="mcb")
                elif ("file/report" in topic or "/file" in topic
                      or (isinstance(payload, dict) and str(payload.get("type") or "").strip().lower() == "file")):
                    _wb_handle_mqtt_file_event(self._printer_id, payload)
                elif ("skip/report" in topic
                      or (isinstance(payload, dict) and str(payload.get("type") or "").strip().lower() == "skip")):
                    _wb_handle_mqtt_skip_event(self._printer_id, payload)
                elif ("buried/report" in topic
                      or (isinstance(payload, dict) and str(payload.get("action") or "") == "PrintStart")):
                    _wb_handle_mqtt_print_start_objects(self._printer_id, payload)
        except Exception:
            pass


# ============================================================================
# Status formatting for the dashboard
# ============================================================================

def _walk(obj, depth=0):
    if depth > 8:
        return
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk(value, depth + 1)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk(value, depth + 1)
    elif isinstance(obj, str):
        text = obj.strip()
        if text[:1] in "{[" or text[:1] == '"':
            try:
                decoded = json.loads(text)
            except Exception:
                return
            if decoded is not obj:
                yield from _walk(decoded, depth + 1)


def _find(payloads, keys):
    """Find the first non-empty value for the first matching key, in order."""
    for key in keys:
        for payload in payloads:
            if payload is None:
                continue
            for obj in _walk(payload):
                if isinstance(obj, dict) and key in obj:
                    value = obj.get(key)
                    if value not in (None, "", [], {}):
                        return value
    return None


def _as_float(value):
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            value = value.strip().rstrip("%")
        return float(value)
    except Exception:
        return None


def _as_int(value):
    try:
        if isinstance(value, bool):
            return None
        return int(value)
    except Exception:
        return None


def _progress_percent(payloads):
    value = _find(payloads, ["progress", "print_progress", "percent", "percentage", "rate"])
    num = _as_float(value)
    if num is None:
        return None
    # Only scale true fractional ratios (0 < num < 1); integer 1 means 1%, NOT 100%!
    if 0 < num < 1:
        num *= 100.0
    return round(num, 1)


def _metric_float(value, minimum=0.0):
    """Parse a numeric metric; Anycubic uses -1 for "not reported"."""
    num = _as_float(value)
    if num is None or num < minimum:
        return None
    return num


def _metric_int(value, minimum=0):
    """Parse an integer metric, also accepting float-looking strings."""
    num = _as_float(value)
    if num is None or num < minimum:
        return None
    return int(num)


def _gcode_key(name):
    """Normalise a G-code name so cloud and local records can be matched."""
    base = os.path.basename(str(name or "")).strip().lower()
    for ext in WATCH_EXTENSIONS:
        if base.endswith(ext):
            base = base[:-len(ext)]
            break
    return base


# ============================================================================
# Watch folder (G-code source for upload)
# ============================================================================

_watch_lock = threading.Lock()
_watch_wake = threading.Event()
_watch_stop = threading.Event()
_watch_thread = None
_watch_state = {
    "dir": "",          # configured folder path used for the cached scan
    "resolved": "",     # realpath that was actually scanned
    "items": [],
    "error": "",
    "scanning": False,
    "scan_started": 0.0,
    "last_scan": 0.0,
    "last_ok": 0.0,
    "force": False,
}


def _inside_watch_roots(path):
    try:
        return any(path == root or path.startswith(root + os.sep) for root in WATCH_ROOTS)
    except Exception:
        return False


def _normalize_watch_dir(value):
    """Return ``(path, error)`` for a folder typed into the UI.

    This is pure string manipulation so it is safe on the UI thread. The
    watcher thread still checks that the folder exists and resolves inside the
    allowed roots before reading it.
    """
    raw = str(value if value is not None else "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1].strip()
    if not raw:
        return DEFAULT_WATCH_DIR, ""
    try:
        path = os.path.normpath(os.path.expanduser(raw))
    except Exception:
        return "", "That folder path could not be understood."
    if not os.path.isabs(path):
        return path, ("Enter a full folder path, for example ~/Downloads or "
                      "/Users/you/Desktop/models.")
    if not _inside_watch_roots(path):
        return path, ("The watch folder must be inside Downloads, Desktop or "
                      "Documents, because those are the folders the plugin is "
                      "allowed to read.")
    return path, ""


def watch_dir_status():
    """Return the configured watch folder without touching the filesystem.

    build_status() calls this on the UI thread, so it must stay pure string
    manipulation. The watcher thread verifies that the folder exists and can
    actually be read, and reports those problems through its snapshot.
    """
    with STATE.lock:
        raw = STATE.watch_dir or DEFAULT_WATCH_DIR
    path, error = _normalize_watch_dir(raw)
    if error:
        return {
            "path": path or str(raw),
            "error": error,
            "allowed": list(WATCH_ROOTS),
        }
    return {"path": path, "error": "", "allowed": list(WATCH_ROOTS)}


def _safe_gcode_path(path):
    """Resolve a user-supplied path, refusing anything outside the watch folder."""
    try:
        real = os.path.realpath(os.path.expanduser(str(path or "")))
    except Exception:
        return None
    status = watch_dir_status()
    if status["error"]:
        return None
    try:
        root = os.path.realpath(status["path"])
    except Exception:
        return None
    if not _inside_watch_roots(root):
        return None
    try:
        if os.path.commonpath([real, root]) != root:
            return None
    except ValueError:
        return None
    if not real.lower().endswith(WATCH_EXTENSIONS):
        return None
    if not os.path.isfile(real):
        return None
    return real


def _decorate_file(item, now):
    item = dict(item)
    item["age"] = round(max(0.0, now - item.get("mtime", now)), 1)
    item["size_text"] = _fmt_size(item.get("size", 0))
    return item


# OrcaSlicer, PrusaSlicer and Cura all put the layer total near the start of
# the file. Only this header is read: scanning a 30 MB G-code every five
# seconds just to count layers would make the watcher pointless.
_GCODE_HEADER_BYTES = 131072
_GCODE_LAYER_PATTERNS = (
    re.compile(r"^;\s*total layer number\s*:\s*(\d+)", re.IGNORECASE),
    re.compile(r"^;\s*total_layers?\s*[:=]\s*(\d+)", re.IGNORECASE),
    re.compile(r"^;\s*layer_count\s*[:=]\s*(\d+)", re.IGNORECASE),
    re.compile(r"^;\s*layer num/total_layer_count\s*:\s*\d+\s*/\s*(\d+)",
               re.IGNORECASE),
)
_layer_count_cache = {}
_layer_count_lock = threading.Lock()


def _gcode_total_layers(path, mtime=0.0, size=0):
    """Read a G-code header's total layer count, cached by file identity."""
    try:
        key = (os.path.realpath(path), round(float(mtime or 0), 3),
               int(size or 0))
    except Exception:
        return None
    with _layer_count_lock:
        if key in _layer_count_cache:
            return _layer_count_cache[key]

    count = None
    try:
        with open(path, "rb") as fh:
            head = fh.read(_GCODE_HEADER_BYTES).decode("utf-8", "replace")
        for line in head.splitlines():
            for pattern in _GCODE_LAYER_PATTERNS:
                match = pattern.match(line)
                if not match:
                    continue
                value = int(match.group(1))
                if value > 0:
                    count = value
                    break
            if count is not None:
                break
    except (OSError, ValueError):
        count = None

    with _layer_count_lock:
        if len(_layer_count_cache) > 200:
            _layer_count_cache.clear()
        _layer_count_cache[key] = count
    return count


def _scan_watch_dir(status):
    """Enumerate the watch folder. Runs on the watcher thread only."""
    display = status["path"]
    if status["error"]:
        return display, [], status["error"]
    try:
        real = os.path.realpath(display)
    except Exception as exc:
        return display, [], "Could not resolve the watch folder: %s" % exc
    if not _inside_watch_roots(real):
        return real, [], ("The watch folder resolves outside Downloads, Desktop and "
                          "Documents, so the plugin will not read it.")
    try:
        if not os.path.isdir(real):
            return real, [], "That watch folder does not exist."
        items = []
        with os.scandir(real) as entries:
            for entry in entries:
                try:
                    if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                        continue
                    if not entry.name.lower().endswith(WATCH_EXTENSIONS):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                path = os.path.join(real, entry.name)
                items.append({
                    "name": entry.name,
                    "path": path,
                    "size": int(info.st_size),
                    "mtime": float(info.st_mtime),
                    "layers": _gcode_total_layers(
                        path, info.st_mtime, info.st_size),
                })
    except Exception as exc:
        return real, [], "Could not read the watch folder: %s" % exc

    items.sort(key=lambda item: item["mtime"], reverse=True)
    return real, items[:WATCH_FILE_LIMIT], ""


def _watch_scan_sync(force=False):
    """Synchronous scan used by tests and as a WATCH_BACKGROUND=False fallback."""
    now = _now()
    status = watch_dir_status()
    with _watch_lock:
        cached = (
            not force
            and _watch_state["dir"] == status["path"]
            and not _watch_state["scanning"]
            and (now - _watch_state["last_scan"]) < WATCH_CACHE_SECONDS
        )
        if cached:
            items = [dict(item) for item in _watch_state["items"]]
            error = _watch_state["error"]
            return [_decorate_file(item, now) for item in items], error
        _watch_state["dir"] = status["path"]
        _watch_state["scanning"] = True
        _watch_state["scan_started"] = now
        _watch_state["error"] = ""

    resolved, items, error = _scan_watch_dir(status)
    finished = _now()
    with _watch_lock:
        _watch_state["scanning"] = False
        _watch_state["resolved"] = resolved
        _watch_state["last_scan"] = finished
        _watch_state["items"] = [dict(item) for item in items]
        _watch_state["error"] = error
        if not error:
            _watch_state["last_ok"] = finished
    return [_decorate_file(item, finished) for item in items], error


def _watch_loop():
    """One daemon thread owns all watch-folder filesystem I/O."""
    while not _watch_stop.is_set():
        try:
            status = watch_dir_status()
            now = _now()
            with _watch_lock:
                force = bool(_watch_state["force"])
                last_scan = _watch_state["last_scan"]
                last_dir = _watch_state["dir"]
            changed = status["path"] != last_dir
            due = (
                force
                or changed
                or last_scan <= 0
                or (now - last_scan) >= WATCH_SCAN_INTERVAL
            )
            if not due:
                _watch_wake.wait(1.0)
                _watch_wake.clear()
                continue

            with _watch_lock:
                _watch_state["force"] = False
                _watch_state["dir"] = status["path"]
                _watch_state["scanning"] = True
                _watch_state["scan_started"] = _now()
                _watch_state["error"] = ""

            resolved, items, error = _scan_watch_dir(status)
            finished = _now()
            with _watch_lock:
                _watch_state["scanning"] = False
                _watch_state["resolved"] = resolved
                _watch_state["last_scan"] = finished
                _watch_state["items"] = [dict(item) for item in items]
                _watch_state["error"] = error
                if not error:
                    _watch_state["last_ok"] = finished
        except Exception as exc:
            with _watch_lock:
                _watch_state["scanning"] = False
                _watch_state["error"] = "Watch folder scan failed: %s" % exc
                _watch_state["last_scan"] = _now()

        # A force request arriving during the scan leaves force=True, so the
        # next pass rescans immediately after this wait is woken.
        _watch_wake.wait(WATCH_SCAN_INTERVAL)
        _watch_wake.clear()


def ensure_watch_thread():
    """Start the watcher once; safe to call repeatedly."""
    global _watch_thread
    if not WATCH_BACKGROUND:
        return None
    with _watch_lock:
        thread = _watch_thread
        if thread is not None and thread.is_alive():
            return thread
        _watch_stop.clear()
        thread = threading.Thread(target=_watch_loop, name="anycubic-watch", daemon=True)
        _watch_thread = thread
    thread.start()
    return thread


def stop_watch_thread():
    """Ask the watcher to stop. Never joins: it may be blocked in scandir()."""
    global _watch_thread
    _watch_stop.set()
    _watch_wake.set()
    with _watch_lock:
        _watch_thread = None


def request_watch_refresh(force=True):
    """Ask the watcher to rescan without doing any filesystem I/O here."""
    with _watch_lock:
        if force:
            _watch_state["force"] = True
    _watch_wake.set()
    ensure_watch_thread()


def watch_snapshot():
    """Return the cached watch-folder state. This never touches the filesystem."""
    status = watch_dir_status()
    now = _now()
    with _watch_lock:
        items = [dict(item) for item in _watch_state["items"]]
        state_dir = _watch_state["dir"]
        error = _watch_state["error"]
        scanning = bool(_watch_state["scanning"])
        scan_started = _watch_state["scan_started"]
        last_scan = _watch_state["last_scan"]

    # Never show files from a folder that is no longer configured.
    if state_dir != status["path"]:
        items = []
    if status["error"]:
        error = status["error"]

    stalled = bool(
        scanning and scan_started and (now - scan_started) > WATCH_STALL_SECONDS
    )
    if stalled:
        error = (
            "The watch-folder scan has been stuck for %d seconds. macOS may be "
            "waiting for file-access permission. Approve the prompt, then reopen "
            "the Anycubic Cloud tab; if it stays stuck, restart OrcaSlicer."
            % int(now - scan_started)
        )
    if stalled:
        mode = "stalled"
    elif scanning:
        mode = "scanning"
    elif status["error"] or error:
        mode = "error"
    elif last_scan:
        mode = "ready"
    else:
        mode = "idle"

    return {
        "path": status["path"],
        "error": error,
        "allowed": status["allowed"],
        "files": [_decorate_file(item, now) for item in items],
        "scanning": scanning,
        "stalled": stalled,
        "status": mode,
        "scan_age": round(now - last_scan, 1) if last_scan else None,
        "last_scan": last_scan or None,
    }


def watch_files(force=False):
    """Return ``(items, error)`` for the newest G-code files in the watch folder.

    With WATCH_BACKGROUND enabled this only reads the watcher's cached snapshot
    and (for force=True) wakes the watcher. It never blocks on the filesystem.
    """
    if WATCH_BACKGROUND:
        if force:
            request_watch_refresh(force=True)
        snapshot = watch_snapshot()
        return snapshot["files"], snapshot["error"]
    return _watch_scan_sync(force=force)


# ============================================================================
# Cloud upload (lock -> S3 PUT -> claim -> unlock)
# ============================================================================

class UploadError(RuntimeError):
    pass


class _UploadReader:
    """File wrapper so the S3 PUT can report progress to the dashboard."""

    def __init__(self, handle, size, on_bytes):
        self.handle = handle
        self.size = max(1, int(size))
        self.on_bytes = on_bytes
        self.sent = 0

    def read(self, amount=-1):
        chunk = self.handle.read(amount)
        if chunk:
            self.sent += len(chunk)
            try:
                self.on_bytes(self.sent, self.size)
            except Exception:
                pass
        return chunk

    def close(self):
        try:
            self.handle.close()
        except Exception:
            pass


def _put_presigned(url, path, size, on_progress=None):
    """PUT the file body to the signed S3 URL, reporting 0-100 percent."""
    from urllib import error as urlerror
    from urllib import request as urlrequest

    last = [0.0]

    def on_bytes(sent, total):
        if on_progress is None:
            return
        now = _now()
        if sent < total and (now - last[0]) < 0.4:
            return
        last[0] = now
        on_progress(min(100.0, sent * 100.0 / total))

    try:
        handle = open(path, "rb")
    except OSError as exc:
        raise UploadError("Could not open the file: %s" % exc)
    reader = _UploadReader(handle, size, on_bytes)
    req = urlrequest.Request(url, data=reader, method="PUT")
    req.add_header("Content-Length", str(int(size)))
    req.add_header("Content-Type", "application/octet-stream")
    try:
        with urlrequest.urlopen(req, timeout=600) as resp:
            try:
                resp.read(4096)
            except Exception:
                pass
            if resp.status not in (200, 201):
                raise UploadError("Cloud storage rejected the upload (HTTP %s)." % resp.status)
    except urlerror.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", "replace").strip()
        except Exception:
            pass
        raise UploadError("Cloud storage rejected the upload (HTTP %s)%s" % (
            exc.code, ": " + detail if detail else "."))
    except UploadError:
        raise
    except Exception as exc:
        raise UploadError("Upload failed: %s" % exc)
    finally:
        reader.close()

    if on_progress is not None:
        on_progress(100.0)


def _put_presigned_bytes(url, data, on_progress=None):
    """PUT an in-memory G-code body to the signed S3 URL."""
    from urllib import error as urlerror
    from urllib import request as urlrequest

    size = len(data)
    req = urlrequest.Request(url, data=data, method="PUT")
    req.add_header("Content-Length", str(size))
    req.add_header("Content-Type", "application/octet-stream")
    try:
        with urlrequest.urlopen(req, timeout=600) as resp:
            try:
                resp.read(4096)
            except Exception:
                pass
            if resp.status not in (200, 201):
                raise UploadError(
                    "Cloud storage rejected the upload (HTTP %s)." % resp.status)
    except urlerror.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", "replace").strip()
        except Exception:
            pass
        raise UploadError("Cloud storage rejected the upload (HTTP %s)%s" % (
            exc.code, ": " + detail if detail else "."))
    except UploadError:
        raise
    except Exception as exc:
        raise UploadError("Upload failed: %s" % exc)

    if on_progress is not None:
        on_progress(100.0)


def _upload_gcode_common(source, name, size, on_progress=None):
    """Upload a path or in-memory body and return ``{file_id, name, size}``.

    ``source`` is either a filesystem path (streamed, used by the folder panel)
    or bytes (used by the localhost bridge). ``on_progress(phase, percent)`` is
    called with phases lock/upload/claim/unlock/done. The cloud lock is always
    released, and a lock without a claimed file is deleted again.
    """
    def report(phase, percent):
        if on_progress is None:
            return
        try:
            on_progress(phase, max(0.0, min(100.0, float(percent))))
        except Exception:
            pass

    with STATE.lock:
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
    if not logged_in or not token:
        raise UploadError("Sign in before uploading.")

    _cache_gcode_object_geometry(source, name)

    save_cloud = bool(_get_wb_print_prefs().get("save_to_cloud", False))
    report("lock", 1.0)
    try:
        lock = _http_json(
            "POST", UPLOAD_LOCK_PATH,
            {"size": size, "name": name, "is_temp_file": 0 if save_cloud else 1},
            token=token, timeout=30,
        )
    except Exception as exc:
        raise UploadError("Could not reserve cloud storage: %s" % exc)
    if lock.get("code") != 1:
        raise UploadError("Could not reserve cloud storage: %s" % (
            lock.get("msg") or "code %s" % lock.get("code")))

    info = lock.get("data") if isinstance(lock.get("data"), dict) else {}
    lock_id = info.get("id")
    presigned = info.get("preSignUrl") or info.get("url")
    if not lock_id or not isinstance(presigned, str) or not presigned.startswith("http"):
        raise UploadError("Cloud storage did not return an upload URL.")

    file_id = None
    try:
        report("upload", 2.0)
        progress = lambda pct: report("upload", 2.0 + pct * 0.9)
        if isinstance(source, (bytes, bytearray, memoryview)):
            _put_presigned_bytes(presigned, bytes(source), progress)
        else:
            _put_presigned(presigned, source, size, progress)
        report("claim", 93.0)
        try:
            claim = _http_json(
                "POST", UPLOAD_CLAIM_PATH,
                {"user_lock_space_id": lock_id},
                token=token, timeout=60,
            )
        except Exception as exc:
            raise UploadError("The upload finished but registering it failed: %s" % exc)
        if claim.get("code") != 1:
            raise UploadError("The upload finished but registering it failed: %s" % (
                claim.get("msg") or "code %s" % claim.get("code")))
        claimed = claim.get("data") if isinstance(claim.get("data"), dict) else {}
        file_id = claimed.get("id")
        if not file_id:
            raise UploadError("The cloud did not return a file id for the upload.")
    finally:
        report("unlock", 98.0)
        try:
            _http_json(
                "POST", UPLOAD_UNLOCK_PATH,
                {"id": lock_id, "is_delete_cos": 0 if file_id else 1},
                token=token, timeout=30,
            )
        except Exception:
            pass

    report("done", 100.0)
    return {"file_id": int(file_id), "name": name, "size": size}


def upload_gcode(path, on_progress=None):
    """Upload one G-code file from the watch folder."""
    real = _safe_gcode_path(path)
    if real is None:
        raise UploadError("Choose a .gcode file inside the watch folder.")
    name = os.path.basename(real)
    try:
        size = int(os.path.getsize(real))
    except OSError as exc:
        raise UploadError("Could not read the file: %s" % exc)
    if size <= 0:
        raise UploadError("That G-code file is empty.")
    return _upload_gcode_common(real, name, size, on_progress)


def _wrap_gcode_as_3mf(gcode_bytes, gcode_name):
    """Wrap an enriched multicolor .gcode into an Anycubic Slicer Next compatible
    .gcode.3mf ZIP (Metadata/plate_1.gcode + project_settings.config + slice_info.config)
    so Kobra X / S1 firmware (gklib) reads flush_volumes_matrix natively."""
    try:
        tail = gcode_bytes[-131072:].decode("utf-8", errors="ignore")
        m_mat = re.search(r";\s*flush_volumes_matrix\s*=\s*([0-9.,\s]+)", tail)
        if not m_mat:
            return None, None
        flush_mat = [str(x.strip()) for x in m_mat.group(1).split(",") if x.strip()]
        mat_n = int(round(len(flush_mat) ** 0.5))
        if mat_n < 2 or mat_n * mat_n != len(flush_mat):
            return None, None
        m_vec = re.search(r";\s*flush_volumes_vector\s*=\s*([0-9.,\s]+)", tail)
        flush_vec = [str(x.strip()) for x in m_vec.group(1).split(",") if x.strip()] if m_vec else ["140"] * (mat_n * 2)
        meta = _parse_gcode_metadata(gcode_bytes)
        used_fils = meta.get("filaments") or []
        if len(used_fils) < 2:
            return None, None

        # Build flush_volumes_chan_multipliers_str matching AnycubicSlicerNext
        m_cols = re.search(r";\s*filament_colour\s*=\s*([^\r\n]+)", tail)
        raw_cols = [c.strip().upper() for c in m_cols.group(1).split(";") if c.strip()] if m_cols else []
        chan_mult_map = {c: 1 for c in raw_cols} if raw_cols else {}
        proj_cfg = {
            "flush_into_infill": "0",
            "flush_into_objects": "0",
            "flush_into_support": "0",
            "flush_multiplier": "1",
            "printer_flush_multiplier": "1",
            "flush_volumes_chan_multipliers": ["1"] * mat_n,
            "flush_volumes_chan_multipliers_str": json.dumps(chan_mult_map, separators=(",", ":")),
            "flush_volumes_matrix": flush_mat,
            "flush_volumes_vector": flush_vec,
        }
        weight_g = meta.get("weight_g") or 0.0
        time_sec = meta.get("time_sec") or 0
        fil_xml_lines = []
        for f in used_fils:
            fid = int(f.get("paint_index", 0)) + 1
            fhex = str(f.get("hex") or "#FFFFFF").upper()
            fmat = str(f.get("material") or "PLA")
            fg = float(f.get("grams") or 0.0)
            fm = round(fg / 2.98, 2) if fg > 0 else 0.0
            fil_xml_lines.append(
                f'    <filament id="{fid}" tray_info_idx="GFPLA" type="{fmat}" color="{fhex}" used_m="{fm}" used_g="{fg:.2f}" />'
            )
        m_model = re.search(r";\s*printer_model\s*=\s*([^\r\n]+)", tail)
        printer_model_id = (m_model.group(1).strip().replace('"', "") if m_model else "") or "Anycubic Kobra X"
        m_noz = re.search(r";\s*nozzle_diameter\s*=\s*([0-9.]+)", tail)
        nozzle_diam = m_noz.group(1).strip() if m_noz else "0.4"
        slice_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<config>\n'
            '  <header>\n'
            '    <header_item key="X-ACNext-Client-Type" value="slicer"/>\n'
            '    <header_item key="X-ACNext-Client-Version" value="2.0.0.7 20261126120133"/>\n'
            '  </header>\n'
            '  <plate>\n'
            '    <metadata key="index" value="1"/>\n'
            f'    <metadata key="printer_model_id" value="{printer_model_id}"/>\n'
            f'    <metadata key="nozzle_diameters" value="{nozzle_diam}"/>\n'
            '    <metadata key="timelapse_type" value="0"/>\n'
            f'    <metadata key="prediction" value="{int(time_sec)}"/>\n'
            f'    <metadata key="weight" value="{float(weight_g):.2f}"/>\n'
            '    <metadata key="outside" value="false"/>\n'
            '    <metadata key="support_used" value="false"/>\n'
            '    <metadata key="label_object_enabled" value="false"/>\n'
            + "\n".join(fil_xml_lines) + "\n"
            '  </plate>\n'
            '</config>\n'
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
            ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
            ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
            ' <Default Extension="png" ContentType="image/png"/>\n'
            ' <Default Extension="gcode" ContentType="text/x.gcode"/>\n'
            '</Types>\n'
        )
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            ' <Relationship Target="/Metadata/plate_1.png" Id="rel-2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/>\n'
            '</Relationships>\n'
        )
        md5_hex = hashlib.md5(gcode_bytes).hexdigest().upper()
        # Extract header+thumbnail metadata block for Metadata/plate_1.gcode.metadata
        meta_end = gcode_bytes.find(b"; THUMBNAIL_BLOCK_END")
        if meta_end >= 0:
            meta_bytes = gcode_bytes[:meta_end + len(b"; THUMBNAIL_BLOCK_END")] + b"\n"
        else:
            hdr_end = gcode_bytes.find(b"; HEADER_BLOCK_END")
            meta_bytes = (gcode_bytes[:hdr_end + len(b"; HEADER_BLOCK_END")] + b"\n") if hdr_end >= 0 else gcode_bytes[:4096]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", rels_xml)
            zf.writestr("Metadata/plate_1.gcode", gcode_bytes)
            zf.writestr("Metadata/plate_1.gcode.md5", md5_hex)
            zf.writestr("Metadata/plate_1.gcode.metadata", meta_bytes)
            zf.writestr("Metadata/project_settings.config", json.dumps(proj_cfg, indent=2))
            zf.writestr("Metadata/slice_info.config", slice_xml)
            thumb_b64 = meta.get("thumbnail")
            if thumb_b64:
                try:
                    raw_png = base64.b64decode(thumb_b64.split(",", 1)[-1])
                    zf.writestr("Metadata/plate_1.png", raw_png)
                    zf.writestr("Metadata/plate_1_small.png", raw_png)
                except Exception:
                    pass
        base_n = gcode_name if gcode_name.lower().endswith(".gcode.3mf") else (gcode_name + ".3mf")
        return buf.getvalue(), base_n
    except Exception:
        return None, None


def upload_gcode_bytes(data, name, on_progress=None, bundle_bytes=None, bundle_name=None):
    """Upload G-code (or full .gcode.3mf bundle when provided/multicolor) held in memory."""
    name = os.path.basename(str(name or "").replace("\\", "/")).strip()
    if not name:
        name = "upload.gcode"
    if not name.lower().endswith(WATCH_EXTENSIONS):
        raise UploadError("Only .gcode files can be sent to the local bridge.")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise UploadError("The bridge upload body was not a file.")
    body = bytes(data)
    if not body:
        raise UploadError("That G-code file is empty.")
    body = _ensure_anycubic_gcode_metadata(body)
    # Cache skip-object geometry from the extracted G-code first
    _cache_gcode_object_geometry(body, bundle_name or name)
    # If multicolor and OrcaSlicer sent standalone .gcode, wrap it into a .gcode.3mf bundle
    # so Kobra X / S1 / 3 firmware reads flush_volumes_matrix natively.
    if not bundle_bytes:
        bundle_bytes, bundle_name = _wrap_gcode_as_3mf(body, name)
    if bundle_bytes and bundle_name and str(bundle_name).lower().endswith(".gcode.3mf"):
        try:
            b_bytes = bytes(bundle_bytes)
            b_name = os.path.basename(str(bundle_name).replace("\\", "/")).strip()
            return _upload_gcode_common(b_bytes, b_name, len(b_bytes), on_progress)
        except Exception:
            pass
    return _upload_gcode_common(body, name, len(body), on_progress)


# ============================================================================
# Start print (order 1, cloud file)
# ============================================================================

def _find_first_payload(payloads, keys):
    """Payload-first lookup: prefer any matching key in the fresher payload before falling back."""
    for payload in payloads:
        if payload is None:
            continue
        for key in keys:
            for obj in _walk(payload):
                if isinstance(obj, dict) and key in obj:
                    value = obj.get(key)
                    if value not in (None, "", [], {}):
                        return value
    return None


def _live_print_running(payloads):
    """True when the live MQTT report shows a job running right now."""
    progress = _progress_percent(payloads)
    # Finished job (progress >= 100) is never "running", regardless of state string.
    if progress is not None and progress >= 100:
        return False
    IDLE_STATES = {"free", "idle", "ready", "stop", "stopped", "stoped", "cancel", "cancelled", "canceled", "complete", "completed", "finish", "finished", "failed"}
    state = _find_first_payload(payloads, ["print_status", "state", "status"])
    if state is not None and not isinstance(state, bool):
        s_low = str(state).strip().lower()
        if s_low in IDLE_STATES:
            return False
        if s_low in BUSY_STATES or any(sub in s_low for sub in BUSY_STATE_SUBSTRINGS):
            return True
    return progress is not None and 0 < progress < 100


def _print_in_progress(printer=None, projects=None):
    """Is a job running right now on ``printer`` (or the selected printer)?"""
    with STATE.lock:
        cur_printer = dict(STATE.printer or {})
        connected = STATE.mqtt_connected
        mqtt_pid = STATE.mqtt_printer_id
        last_message = STATE.last_message_ts
        print_payload = STATE.print_payload
        status_payload = STATE.status_payload
        cached_project = dict(STATE.project) if isinstance(STATE.project, dict) else None

    target_id = (
        printer.get("id")
        if isinstance(printer, dict) and printer.get("id") is not None
        else cur_printer.get("id")
    )

    # Only use live MQTT payloads if they belong to this exact printer.
    mqtt_matches = (
        target_id is not None
        and mqtt_pid is not None
        and str(mqtt_pid) == str(target_id)
    )
    payloads = [print_payload, status_payload] if mqtt_matches else [None, None]

    # Pick the cloud project belonging to target_id.
    if projects is not None and target_id is not None:
        project = find_active_project(projects, target_id)
    elif cached_project is not None and (target_id is None or _project_for_printer(cached_project, target_id)):
        project = cached_project
    else:
        project = None

    STOP_STATES = {"stop", "stopped", "stoped", "cancel", "cancelled", "canceled", "failed"}
    IDLE_STATES = {"free", "idle", "ready", "complete", "completed", "finish", "finished"}
    in_startup_grace = (_now() - _get_print_started_ts(target_id)) < 120.0
    project_is_active = _project_active(project)
    project_progress = _metric_float(project.get("progress")) if project else None
    project_running = project_is_active and (project_progress is None or project_progress < 100)

    age = round(_now() - last_message, 1) if (mqtt_matches and last_message) else None
    if mqtt_matches and connected and age is not None and age <= STALE_AFTER:
        if _live_print_running(payloads):
            return True
        # Inspect fresh print_payload first; never let a stale status_payload override an active cloud project!
        live_state = _find_first_payload([print_payload], ["print_status", "state", "status"])
        live_low = str(live_state).strip().lower() if live_state is not None else ""
        live_pct = _progress_percent([print_payload])
        project_rem = _metric_float(project.get("remain_time")) if project else None
        if live_pct is not None and live_pct >= 100 and not in_startup_grace:
            # Never let a sub-action 100% (e.g. download/leveling) kill an active cloud job
            # that still reports remaining time and < 99% progress unless state is finished/stopped.
            if (live_low in (STOP_STATES | IDLE_STATES)) or (not project_running) or (project_rem is not None and project_rem <= 0):
                return False
        if live_low in STOP_STATES and not in_startup_grace:
            return False
        if not project_running and not in_startup_grace:
            # No active cloud project; check status_payload as fallback
            st_state = _find_first_payload([status_payload], ["print_status", "state", "status"])
            st_low = str(st_state).strip().lower() if st_state is not None else ""
            if st_low in (STOP_STATES | IDLE_STATES):
                return False

    if project_running:
        return True
    if in_startup_grace:
        return True
    return False


def print_preflight(refresh=False):
    """Check that a new print may be started on the currently selected printer."""
    with STATE.lock:
        printer = dict(STATE.printer or {})
        logged_in = STATE.is_logged_in()
    if not logged_in:
        return False, "Sign in before uploading to print."
    if not printer.get("id"):
        return False, "Select a printer before uploading to print."

    fresh_projects = None
    if refresh:
        try:
            fresh = select_printer_by_id(printer["id"])
        except Exception as exc:
            return False, "Could not check the printer: %s" % exc
        if fresh is not None:
            printer = fresh
        try:
            fresh_projects = get_projects()
            active = find_active_project(fresh_projects, printer.get("id"))
            with STATE.lock:
                if str((STATE.printer or {}).get("id")) == str(printer.get("id")):
                    STATE.project = dict(active) if active else None
                    STATE.project_ts = _now()
                    STATE.project_error = ""
        except Exception:
            fresh_projects = None

    if printer.get("device_status") != 1:
        return False, "The printer is offline on Anycubic Cloud. Bring it online before starting a print."

    # The cloud's cached printer snapshot stays busy after a job ends, so a
    # stale "busy" is not allowed to block this plugin's own Print button.
    if _print_in_progress(printer, projects=fresh_projects):
        return False, "A print is already in progress. This plugin will not interrupt it."

    return True, ""


def print_preflight_for_dialog():
    """Preflight when the Start Print dialog will let the user choose any printer.

    Never blocks just because the currently selected dashboard printer is busy
    or offline, as long as another online idle printer exists on the account.
    """
    with STATE.lock:
        logged_in = STATE.is_logged_in()
    if not logged_in:
        return False, "Sign in before uploading to print."
    try:
        printers = get_printers()
    except Exception as exc:
        return False, "Could not check printers: %s" % exc
    if not printers:
        return False, "No printers found on this Anycubic account."

    try:
        projects = get_projects()
    except Exception:
        projects = None

    online_printers = [p for p in printers if p.get("device_status") == 1]
    if not online_printers:
        return False, "All printers are offline on Anycubic Cloud. Bring a printer online before starting a print."

    for pr in online_printers:
        if not _print_in_progress(pr, projects=projects):
            return True, ""

    if len(printers) == 1:
        return False, "A print is already in progress. This plugin will not interrupt it."
    return False, "All online printers already have a print in progress. This plugin will not interrupt them."


def _parse_hex_rgb(hex_str):
    s = str(hex_str or "").strip().lstrip("#")
    if len(s) >= 6:
        try:
            return [int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)]
        except Exception:
            pass
    return [140, 140, 140]


def _rgb_to_hex(rgb):
    if isinstance(rgb, list) and len(rgb) >= 3:
        return "#%02x%02x%02x" % (
            max(0, min(255, int(rgb[0]))),
            max(0, min(255, int(rgb[1]))),
            max(0, min(255, int(rgb[2]))),
        )
    return "#8c8c8c"


def _parse_gcode_metadata(gcode_bytes):
    """Extract thumbnail, time, weight/length, layers, dimensions and used filament colors from G-code bytes."""
    meta = {
        "thumbnail": "",
        "time_str": "",
        "weight_g": None,
        "length_m": None,
        "purge_g": None,
        "toolchanges": 0,
        "total_layers": None,
        "model_size": "",
        "filaments": [],
    }
    if not gcode_bytes:
        return meta
    try:
        head = gcode_bytes[:360000].decode("utf-8", errors="ignore")
        tail = gcode_bytes[-180000:].decode("utf-8", errors="ignore") if len(gcode_bytes) > 360000 else ""
        text = head + "\n" + tail

        # 1. Largest embedded PNG thumbnail
        best_b64 = ""
        best_area = 0
        for m in re.finditer(
            r";\s*thumbnail(?:_PNG)?\s+begin\s+(\d+)x(\d+)\s+\d+\r?\n(.*?);\s*thumbnail(?:_PNG)?\s+end",
            head,
            re.DOTALL | re.IGNORECASE,
        ):
            w, h = int(m.group(1)), int(m.group(2))
            raw_b64 = re.sub(r"[^A-Za-z0-9+/=]", "", m.group(3))
            if raw_b64 and len(raw_b64) <= 300000 and (w * h) >= best_area:
                best_area = w * h
                best_b64 = raw_b64
        if best_b64:
            meta["thumbnail"] = "data:image/png;base64," + best_b64

        # 2. Estimated printing time
        mt = re.search(r";\s*estimated printing time \(normal mode\)\s*=\s*(.+)", text, re.IGNORECASE)
        if not mt:
            mt = re.search(r";\s*total estimated time\s*[:=]\s*(.+)", text, re.IGNORECASE)
        if mt:
            meta["time_str"] = mt.group(1).strip()

        # 3. Per-filament weight [g] & length [mm]
        def _parse_num_list(pattern):
            m = re.search(pattern, text, re.IGNORECASE)
            if not m:
                return []
            parts = re.split(r"[,;\s]+", m.group(1).strip())
            out = []
            for p in parts:
                try:
                    out.append(float(p))
                except Exception:
                    pass
            return out

        used_g_list = _parse_num_list(r";\s*filament used \[g\]\s*=\s*([^\r\n]+)")
        used_mm_list = _parse_num_list(r";\s*filament used \[mm\]\s*=\s*([^\r\n]+)")

        total_g = None
        mg = re.search(r";\s*total filament weight \[g\]\s*=\s*([0-9.]+)", text, re.IGNORECASE)
        if mg:
            total_g = round(float(mg.group(1)), 1)
        elif used_g_list:
            s_g = sum(x for x in used_g_list if x > 0)
            if s_g > 0:
                total_g = round(s_g, 1)
        meta["weight_g"] = total_g

        total_m = None
        ml = re.search(r";\s*total filament length \[mm\]\s*=\s*([0-9.]+)", text, re.IGNORECASE)
        if ml:
            total_m = round(float(ml.group(1)) / 1000.0, 2)
        elif used_mm_list:
            s_mm = sum(x for x in used_mm_list if x > 0)
            if s_mm > 0:
                total_m = round(s_mm / 1000.0, 2)
        meta["length_m"] = total_m

        # 4. Filament colors & types
        colors_hex = []
        mc = re.search(r";\s*(?:filament_colour|extruder_colour)\s*=\s*([^\r\n]+)", text, re.IGNORECASE)
        if mc:
            colors_hex = [c.strip() for c in re.split(r"[;,]", mc.group(1).strip()) if c.strip()]

        types = []
        mtype = re.search(r";\s*filament_type\s*=\s*([^\r\n]+)", text, re.IGNORECASE)
        if mtype:
            types = [t.strip() for t in re.split(r"[;,]", mtype.group(1).strip()) if t.strip()]

        # Determine which tool indexes (0..3) are actually used
        used_indices = []
        if used_g_list:
            used_indices = [i for i, val in enumerate(used_g_list) if val > 0.001]
        elif used_mm_list:
            used_indices = [i for i, val in enumerate(used_mm_list) if val > 0.1]
        if not used_indices:
            used_indices = [0]

        filaments = []
        for idx in used_indices[:4]:
            hx = colors_hex[idx] if idx < len(colors_hex) else "#8c8c8c"
            rgb = _parse_hex_rgb(hx)
            mat = types[idx] if idx < len(types) else "PLA"
            g_val = round(used_g_list[idx], 1) if idx < len(used_g_list) else total_g
            filaments.append({
                "paint_index": idx,
                "color": rgb,
                "hex": _rgb_to_hex(rgb),
                "material": mat or "PLA",
                "grams": g_val,
            })
        meta["filaments"] = filaments

        # 5. Total layers
        mlay = re.search(r";\s*total layer number\s*[:=]\s*(\d+)", text, re.IGNORECASE)
        if not mlay:
            mlay = re.search(r";\s*total_layers\s*[:=]\s*(\d+)", text, re.IGNORECASE)
        if mlay:
            meta["total_layers"] = int(mlay.group(1))

        # 5b. Estimated chute purge [g] from T<n> transitions + flush_volumes_matrix
        try:
            fvm_m = re.search(r";\s*flush_volumes_matrix\s*=\s*([0-9.,\s]+)", text)
            if fvm_m:
                fvm = [float(x.strip()) for x in fvm_m.group(1).split(",") if x.strip()]
                mat_n = int(round(len(fvm) ** 0.5))
                if mat_n >= 2 and mat_n * mat_n == len(fvm):
                    dens_list = _parse_num_list(r";\s*filament_density\s*[:=]\s*([^\r\n]+)")
                    avg_dens = (sum(dens_list) / len(dens_list)) if dens_list else 1.24
                    if avg_dens <= 0:
                        avg_dens = 1.24
                    body_txt = gcode_bytes.decode("utf-8", errors="ignore")
                    curr_t = None
                    t_changes = 0
                    purge_mm3 = 0.0
                    for tm in re.finditer(r"(?m)^T(\d+)\b", body_txt):
                        nxt = int(tm.group(1))
                        if curr_t is not None and nxt != curr_t:
                            t_changes += 1
                            if 0 <= curr_t < mat_n and 0 <= nxt < mat_n:
                                purge_mm3 += fvm[curr_t * mat_n + nxt]
                        curr_t = nxt
                    if t_changes > 0 and purge_mm3 > 0:
                        meta["toolchanges"] = t_changes
                        meta["purge_g"] = round((purge_mm3 / 1000.0) * avg_dens, 1)
        except Exception:
            pass

        # 6. Model dimensions (X, Y, Z in mm)
        msize = re.search(r";\s*model_size\s*[:=]\s*([0-9.,\s]+)", text, re.IGNORECASE)
        if msize:
            meta["model_size"] = msize.group(1).strip()
        else:
            sx = sy = sz = None
            mxy = re.search(r";\s*first_layer_print_size\s*[:=]\s*([0-9.]+)\s*,\s*([0-9.]+)", text, re.IGNORECASE)
            if mxy:
                sx, sy = float(mxy.group(1)), float(mxy.group(2))
            else:
                mmin = re.search(r";\s*first_layer_print_min\s*[:=]\s*([0-9.]+)\s*,\s*([0-9.]+)", text, re.IGNORECASE)
                mmax = re.search(r";\s*first_layer_print_max\s*[:=]\s*([0-9.]+)\s*,\s*([0-9.]+)", text, re.IGNORECASE)
                if mmin and mmax:
                    sx = max(0.0, float(mmax.group(1)) - float(mmin.group(1)))
                    sy = max(0.0, float(mmax.group(2)) - float(mmin.group(2)))
            mz = re.search(r";\s*max_z_height\s*[:=]\s*([0-9.]+)", text, re.IGNORECASE)
            if mz:
                sz = float(mz.group(1))
            if sx is not None and sy is not None and sz is not None:
                meta["model_size"] = "%.2f,%.2f,%.2f" % (sx, sy, sz)
    except Exception:
        pass
    return meta


def _ensure_anycubic_gcode_metadata(gcode_bytes):
    """Append Anycubic Slicer Next compatible footer blocks (total filament used,
    ams_info/paint_info and statistics) and inject Kobra X header flush metadata
    (project_info + flush_multiplier_calculate_by_acnext) when missing."""
    if not gcode_bytes:
        return gcode_bytes
    try:
        head_sample = gcode_bytes[:16384].decode("utf-8", errors="ignore")
        tail_sample = gcode_bytes[-131072:].decode("utf-8", errors="ignore")

        # 1. Inject Anycubic Slicer Next paint_info + project_info flush header for Kobra X firmware
        if not re.search(r";\s*project_info\s*=", head_sample, re.IGNORECASE):
            m_mult = re.search(r";\s*flush_multiplier\s*=\s*([0-9.]+)", tail_sample)
            m_mat = re.search(r";\s*flush_volumes_matrix\s*=\s*([0-9.,\s]+)", tail_sample)
            m_vec = re.search(r";\s*flush_volumes_vector\s*=\s*([0-9.,\s]+)", tail_sample)
            if m_mat:
                try:
                    flush_mult = float(m_mult.group(1)) if m_mult else 1.0
                    flush_mat = [float(x.strip()) for x in m_mat.group(1).split(",") if x.strip()]
                    flush_vec = [float(x.strip()) for x in m_vec.group(1).split(",") if x.strip()] if m_vec else [140.0, 140.0, 140.0, 140.0, 140.0, 140.0]
                    if flush_mat:
                        hdr_lines = []
                        hdr_meta = _parse_gcode_metadata(gcode_bytes)
                        used_fils = hdr_meta.get("filaments") or []
                        if not re.search(r";\s*paint_info\s*=", head_sample, re.IGNORECASE) and used_fils:
                            hdr_paint = [
                                {
                                    "material_type": str(f.get("material") or "PLA"),
                                    "paint_color": list(f.get("color") or [140, 140, 140]),
                                    "paint_index": int(f.get("paint_index", 0)),
                                }
                                for f in used_fils
                            ]
                            hdr_lines.append("; paint_info = " + json.dumps(hdr_paint, separators=(",", ":")))
                        # Keep full N x N flush_volumes_matrix (never shrink, because G-code T<n> uses original tool indices)
                        # and match flush_volumes_chan_multipliers length to N (exact AnycubicSlicerNext format).
                        mat_n = int(round(len(flush_mat) ** 0.5))
                        chan_n = mat_n if (mat_n * mat_n == len(flush_mat) and mat_n > 0) else max(1, len(used_fils))
                        if len(flush_vec) < chan_n * 2:
                            flush_vec = [140.0] * (chan_n * 2)
                        # OrcaSlicer stores already-effective values in flush_volumes_matrix when edited manually,
                        # so use flush_multiplier=1.0 in project_info to avoid scaling them down by 0.7.
                        proj_info = {
                            "flush_multiplier": 1.0,
                            "flush_volumes_chan_multipliers": [1.0] * chan_n,
                            "flush_volumes_matrix": flush_mat,
                            "flush_volumes_vector": flush_vec,
                        }
                        hdr_lines.append("; project_info = " + json.dumps(proj_info, separators=(",", ":")))
                        hdr_lines.append("; flush_multiplier_calculate_by_acnext: 1")
                        hdr_lines.append("; test_mode: 0")
                        hdr_inject = ("\n".join(hdr_lines) + "\n").encode("utf-8")
                        marker = b"; HEADER_BLOCK_END"
                        idx = gcode_bytes.find(marker, 0, 16384)
                        if idx >= 0:
                            gcode_bytes = gcode_bytes[:idx] + hdr_inject + gcode_bytes[idx:]
                        else:
                            gcode_bytes = hdr_inject + gcode_bytes
                        # Match AnycubicSlicerNext generator line so Kobra X firmware enables project_info parser
                        gcode_bytes = re.sub(
                            rb"; generated by OrcaSlicer [^\r\n]+",
                            b"; generated by AnycubicSlicerNext 2.0.0.7 (OrcaSlicer)",
                            gcode_bytes,
                            count=1,
                        )
                        # Inject AnycubicSlicerNext / issue #15696 footer flush keys right after flush_into_support
                        if b"; flush_multiplier_any" not in gcode_bytes[-131072:]:
                            m_cols = re.search(r";\s*filament_colour\s*=\s*([^\r\n]+)", tail_sample)
                            raw_cols = [c.strip().upper() for c in m_cols.group(1).split(";") if c.strip()] if m_cols else []
                            chan_map = {c: 1 for c in raw_cols} if raw_cols else {}
                            chan_str_json = json.dumps(chan_map, separators=(",", ":")).replace('"', '\\"')
                            footer_flush = (
                                "; flush_multiplier_any = 1\n"
                                "; flush_volumes_chan_multipliers = %s\n"
                                "; flush_volumes_chan_multipliers_str = %s\n"
                                "; printer_flush_multiplier = 1\n"
                            ) % (",".join(["1"] * chan_n), chan_str_json)
                            # Keep footer flush_multiplier consistent with project_info (1.0) because Orca matrix is already multiplied
                            tail_start = max(0, len(gcode_bytes) - 131072)
                            tail_bytes = gcode_bytes[tail_start:]
                            footer_flush_bytes = footer_flush.encode("utf-8")
                            tail_bytes = re.sub(
                                rb"(;\s*flush_into_support\s*=\s*[^\r\n]+\r?\n)",
                                lambda m: m.group(1) + footer_flush_bytes,
                                tail_bytes,
                                count=1,
                            )
                            tail_bytes = re.sub(
                                rb"(;\s*flush_multiplier\s*=\s*)[^\r\n]+",
                                rb"\g<1>1",
                                tail_bytes,
                                count=1,
                            )
                            gcode_bytes = gcode_bytes[:tail_start] + tail_bytes
                except Exception:
                    pass

        has_stats = bool(re.search(r";\s*statistics\s*=\s*begin", tail_sample, re.IGNORECASE))
        has_ams = bool(re.search(r";\s*ams_info\s*=\s*begin", tail_sample, re.IGNORECASE))
        has_total_used_g = bool(re.search(r";\s*total filament used \[g\]\s*=", tail_sample, re.IGNORECASE))
        if has_stats and has_ams and has_total_used_g:
            return gcode_bytes

        meta = _parse_gcode_metadata(gcode_bytes)
        lines = []

        # Exact total filament used [g] comment expected by Anycubic Cloud parser
        if not has_total_used_g and meta.get("weight_g") is not None:
            lines.append("; total filament used [g] = %.2f" % float(meta["weight_g"]))

        # Exact ams_info / paint_info block used to display material & weight pills in history
        if not has_ams and meta.get("filaments"):
            paint_info = []
            for f in meta["filaments"]:
                paint_info.append({
                    "material_type": str(f.get("material") or "PLA"),
                    "paint_color": list(f.get("color") or [140, 140, 140]),
                    "paint_index": int(f.get("paint_index", 0)),
                })
            lines.append("")
            lines.append("; ams_info = begin")
            lines.append("; paint_info = " + json.dumps(paint_info, separators=(",", ":")))
            lines.append("; ams_info = end")

        # Exact statistics block used by Anycubic Cloud for consumption, time, dimensions & layers
        if not has_stats:
            stat_lines = []
            if meta.get("length_m") is not None:
                stat_lines.append("; used_filament = %.2f" % float(meta["length_m"]))
            if meta.get("time_str"):
                stat_lines.append("; print_time = %s" % meta["time_str"])
            if meta.get("model_size"):
                stat_lines.append("; model_size = %s" % meta["model_size"])
            if meta.get("total_layers") is not None:
                stat_lines.append("; total_layers = %d" % int(meta["total_layers"]))
            if stat_lines:
                lines.append("")
                lines.append("; statistics = begin")
                lines.extend(stat_lines)
                lines.append("; statistics = end")

        if not lines:
            return gcode_bytes

        suffix = ("\n" + "\n".join(lines) + "\n").encode("utf-8")
        return bytes(gcode_bytes) + suffix
    except Exception:
        return gcode_bytes


def _suggest_slot_mapping(gcode_filaments, printer_slots):
    """Auto-match each G-code filament to the closest non-empty printer slot (supports 4 or 8 ACE channels)."""
    slot_list = list(printer_slots or [])
    max_idx = max(0, len(slot_list) - 1) if slot_list else 3
    valid_slots = [s for s in slot_list if isinstance(s, dict) and not s.get("empty") and isinstance(s.get("rgb"), list)]
    mapping = []
    used_slots = set()
    for f in (gcode_filaments or []):
        p_idx = int(f.get("paint_index", 0))
        p_rgb = f.get("color") or [140, 140, 140]
        p_mat = (f.get("material") or "PLA").upper()
        best_slot = None
        best_score = 1e18
        for s in valid_slots:
            s_idx = int(s.get("index", 0))
            s_rgb = s.get("rgb") or [140, 140, 140]
            dist = ((p_rgb[0] - s_rgb[0]) ** 2 + (p_rgb[1] - s_rgb[1]) ** 2 + (p_rgb[2] - s_rgb[2]) ** 2) ** 0.5
            s_mat = (s.get("material") or "PLA").upper()
            mat_penalty = 0.0 if (s_mat == p_mat or p_mat in s_mat or s_mat in p_mat) else 120.0
            dup_penalty = 80.0 if s_idx in used_slots else 0.0
            score = dist + mat_penalty + dup_penalty
            if score < best_score:
                best_score = score
                best_slot = s_idx
        if best_slot is None:
            best_slot = max(0, min(max_idx, p_idx))
        used_slots.add(best_slot)
        mapping.append(best_slot)
    return mapping


def _start_print_body(file_id, printer_id, options=None, has_ams=True):
    prefs = _get_wb_print_prefs()
    opts = options if isinstance(options, dict) else {}
    auto_leveling = opts["auto_leveling"] if "auto_leveling" in opts else prefs.get("auto_leveling")
    vibration = opts["vibration_compensation"] if "vibration_compensation" in opts else prefs.get("vibration_compensation")
    flow_cal = opts["flow_calibration"] if "flow_calibration" in opts else prefs.get("flow_calibration")
    timelapse = opts["camera_timelapse"] if "camera_timelapse" in opts else prefs.get("camera_timelapse")

    ams_info = None
    raw_map = opts.get("ams_box_mapping")
    if has_ams and isinstance(raw_map, list) and raw_map:
        clean_map = []
        for item in raw_map:
            if not isinstance(item, dict):
                continue
            p_rgb = item.get("paint_color") or [140, 140, 140]
            a_rgb = item.get("ams_color") or p_rgb
            p_rgba = [int(p_rgb[0]), int(p_rgb[1]), int(p_rgb[2]), int(p_rgb[3]) if len(p_rgb) > 3 else 255]
            a_rgba = [int(a_rgb[0]), int(a_rgb[1]), int(a_rgb[2]), int(a_rgb[3]) if len(a_rgb) > 3 else 255]
            clean_map.append({
                "paint_index": int(item.get("paint_index", 0)),
                "ams_index": max(0, min(7, int(item.get("ams_index", 0)))),
                "paint_color": p_rgba,
                "ams_color": a_rgba,
                "material_type": str(item.get("material_type") or "PLA"),
            })
        if clean_map:
            ams_info = {
                "use_ams": True,
                "padding": 0,
                "padding1": 0,
                "padding2": 0,
                "ams_box_mapping": clean_map,
            }

    return {
        "order_id": 1,
        "printer_id": int(printer_id),
        "project_id": 0,
        "data": {
            "filetype": 0,
            "file_key": "",
            "file_name": "",
            "task_settings": {
                "ai_detect": 1 if (prefs.get("ai_spaghetti") or prefs.get("ai_foreign")) else 0,
                "camera_timelapse": 1 if timelapse else 0,
                "auto_leveling": 1 if auto_leveling else 0,
                "vibration_compensation": 1 if vibration else 0,
                "flow_calibration": 1 if flow_cal else 0,
            },
            "file_id": int(file_id),
            "hollow_param": None,
            "is_delete_file": 0 if (bool(opts.get("save_to_cloud")) if "save_to_cloud" in opts else bool(_get_wb_print_prefs().get("save_to_cloud", False))) else 1,
            "matrix": "",
            "project_type": 1,
            "punching_param": None,
            "slice_param": None,
            "slice_size": None,
            "template_id": 0,
        },
        "ams_info": ams_info,
        "settings": None,
    }


def start_print(file_id, printer_id=None, options=None):
    """Start a cloud file with order 1. Returns ``(ok, message)``.

    The printer's current state is re-read first, so a job that started while
    the file was uploading is never interrupted. The cloud occasionally needs
    a moment to index a freshly uploaded file, so only ``No file found`` is
    retried (3 attempts, 3 seconds apart).
    """
    with STATE.lock:
        printer = dict(STATE.printer or {})
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
    if not logged_in or not token:
        return False, "Sign in before starting a print."

    wanted = printer_id or printer.get("id")
    if not wanted:
        return False, "Select a printer before starting a print."
    switched_target = (printer.get("id") is None) or (str(wanted) != str(printer.get("id")))
    if switched_target:
        try:
            stop_monitoring()
        except Exception:
            pass
    try:
        fresh = select_printer_by_id(wanted)
    except Exception as exc:
        return False, "Could not check the printer: %s" % exc
    if fresh is None:
        return False, "That printer is no longer on this Anycubic account."
    printer = fresh
    if switched_target:
        try:
            start_monitoring_for_selection()
        except Exception:
            pass

    if printer.get("device_status") != 1:
        return False, "The printer is offline on Anycubic Cloud."

    fresh_projects = None
    try:
        fresh_projects = get_projects()
        active = find_active_project(fresh_projects, printer.get("id"))
        with STATE.lock:
            if str((STATE.printer or {}).get("id")) == str(printer.get("id")):
                STATE.project = dict(active) if active else None
                STATE.project_ts = _now()
                STATE.project_error = ""
    except Exception:
        fresh_projects = None

    if _print_in_progress(printer, projects=fresh_projects):
        return False, "A print is already in progress on %s. This plugin will not interrupt it." % (
            printer.get("name") or "this printer"
        )

    name = printer.get("name") or "the printer"
    printer_has_ams = bool(printer.get("multi_color_box") or printer.get("color"))
    body = _start_print_body(file_id, printer.get("id"), options=options, has_ams=printer_has_ams)
    last_message = ""
    for attempt in range(START_PRINT_RETRIES):
        try:
            resp = _http_json("POST", SEND_ORDER_PATH, body, token=token, timeout=30)
        except Exception as exc:
            return False, "Start print request failed: %s" % exc

        if resp.get("code") == 1:
            global _wb_last_started_name, _wb_last_started_slots
            _set_print_started_ts(printer.get("id"))
            if isinstance(options, dict) and options.get("file_name"):
                _wb_last_started_name = str(options.get("file_name"))
            if isinstance(options, dict) and options.get("ams_box_mapping"):
                chosen_slots = []
                for m_item in (options.get("ams_box_mapping") or []):
                    if isinstance(m_item, dict):
                        si = _valid_slot_idx(m_item.get("ams_index"))
                        if si is not None and si not in chosen_slots:
                            chosen_slots.append(si)
                _wb_last_started_slots = {
                    "printer_id": printer.get("id"),
                    "slots": sorted(chosen_slots),
                    "ts": _now(),
                }
            else:
                _wb_last_started_slots = None
            with STATE.lock:
                # Clear stale previous job/stop/free payloads so UI immediately shows the starting job
                STATE.status_payload = None
                STATE.print_payload = None
            if isinstance(options, dict):
                _get_wb_print_prefs()
                with _wb_prefs_lock:
                    for k in ("auto_leveling", "vibration_compensation", "flow_calibration", "camera_timelapse"):
                        if k in options:
                            _wb_print_prefs[k] = bool(options[k])
                    _save_wb_print_prefs_locked()
            _on_print_started_prefs()
            return True, "Impressão iniciada em %s." % name
        last_message = str(resp.get("msg") or "code %s" % resp.get("code"))
        if last_message.strip() != "No file found" or attempt == START_PRINT_RETRIES - 1:
            break
        time.sleep(START_PRINT_RETRY_DELAY)

    return False, "The printer rejected the print request: %s" % last_message


# ============================================================================
# Local OctoPrint-compatible bridge (direct print from OrcaSlicer)
# ============================================================================

# Only one upload at a time across the dashboard and the bridge: the cloud
# locks storage per file and the UI has a single progress panel.
_upload_lock = threading.Lock()
_upload_in_flight = False


def _begin_upload():
    global _upload_in_flight
    with _upload_lock:
        if _upload_in_flight:
            return False
        _upload_in_flight = True
        return True


def _end_upload():
    global _upload_in_flight
    with _upload_lock:
        _upload_in_flight = False


_BRIDGE_KEY_SALT = "anycubic-cloud-plugin/bridge/v1"


def _derive_bridge_api_key():
    """A stable API key for this machine.

    The key used to be a random value stored in state.json *inside the plugin
    folder*. The folder is replaced when the plugin is updated or reinstalled,
    so that file — and the key with it — could disappear, changing the key the
    user must paste into OrcaSlicer's printer profile. Deriving it from the
    machine's own identity instead means there is nothing to lose: the same key
    is used on every install of this plugin on this computer.
    """
    import getpass
    import platform
    seed = "|".join([
        _BRIDGE_KEY_SALT,
        str(uuid.getnode()),
        platform.node(),
        getpass.getuser(),
    ])
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _apply_bridge_api_key(key):
    """Update the live bridge's expected key without restarting it.

    The running server captured the key at startup. When a stored key is
    recovered from OrcaSlicer's config, the bridge only has to be told; a
    restart would drop a print in flight.
    """
    with BRIDGE.lock:
        server = BRIDGE.server
        if server is not None:
            try:
                server.api_key = key
            except Exception:
                pass


def _persistent_bridge_key_path():
    """Return a version-independent path for bridge.key so updates never rotate the API key."""
    base = os.path.dirname(_get_data_dir())
    parent = os.path.join(base, "anycubic_cloud_workbench")
    return os.path.join(parent, "bridge.key")


def _load_persistent_bridge_key():
    try:
        p = _persistent_bridge_key_path()
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
                if len(val) >= 16:
                    return val
    except Exception:
        pass
    return ""


def _save_persistent_bridge_key(key):
    if not key or len(str(key).strip()) < 16:
        return
    try:
        p = _persistent_bridge_key_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(str(key).strip() + "\n")
    except Exception:
        pass


def _derive_account_bridge_key():
    """Derive a cross-device stable API key from the signed-in Anycubic account (user_id + email).

    Returns empty string if the user is not signed in with a known email/user_id yet.
    """
    with STATE.lock:
        email = str(STATE.email or "").strip().lower()
        printer = dict(STATE.printer or {})
        project = dict(STATE.project or {}) if STATE.project else {}
    uid = str(printer.get("user_id") or project.get("user_id") or "").strip()
    if not email or not uid:
        return ""
    seed = "|".join([_BRIDGE_KEY_SALT, "acct", uid, email])
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def bridge_api_key():
    """Return the API key for the local bridge.

    Order of preference: cross-device account key (same across all PCs signed
    into the same Anycubic account), persistent bridge.key outside the version
    folder, existing key in STATE, otherwise derived from this machine.
    """
    acct_key = _derive_account_bridge_key()
    if acct_key:
        with STATE.lock:
            if STATE.bridge_api_key != acct_key:
                STATE.bridge_api_key = acct_key
        _apply_bridge_api_key(acct_key)
        _save_persistent_bridge_key(acct_key)
        return acct_key
    persisted = _load_persistent_bridge_key()
    if persisted:
        with STATE.lock:
            if STATE.bridge_api_key != persisted:
                STATE.bridge_api_key = persisted
        return persisted
    with STATE.lock:
        key = STATE.bridge_api_key
    if not key:
        key = _derive_bridge_api_key()
    _save_persistent_bridge_key(key)
    return key


def _parse_multipart_form(content_type, body):
    """Parse a multipart/form-data body into ``{name: {filename, data}}``.

    OrcaSlicer/curl sends the G-code as a raw binary part, so this splits on
    the boundary bytes and keeps the payload untouched. The standard-library
    alternatives either normalise line endings (email) or are removed in
    Python 3.13 (cgi).
    """
    match = re.search(r'boundary="?([^";]+)"?', content_type or "", re.I)
    if not match:
        return {}
    marker = b"--" + match.group(1).encode("latin-1", "replace")
    fields = {}
    for part in body.split(marker)[1:]:
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]

        head, separator, data = part.partition(b"\r\n\r\n")
        if not separator:
            head, separator, data = part.partition(b"\n\n")
        if not separator:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        elif data.endswith(b"\n"):
            data = data[:-1]

        headers = {}
        for line in head.replace(b"\r\n", b"\n").split(b"\n"):
            if b":" not in line:
                continue
            name, value = line.split(b":", 1)
            try:
                headers[name.strip().lower().decode("ascii")] = (
                    value.strip().decode("utf-8", "replace"))
            except Exception:
                continue

        disposition = headers.get("content-disposition", "")
        name_match = re.search(r'\bname="([^"]*)"', disposition)
        if not name_match:
            continue
        filename_match = re.search(r'\bfilename="([^"]*)"', disposition)
        fields[name_match.group(1)] = {
            "filename": filename_match.group(1) if filename_match else None,
            "data": data,
        }
    return fields


def _field_value(fields, name):
    item = fields.get(name) or {}
    return (item.get("data") or b"").decode("utf-8", "replace").strip()


def _gcode_from_3mf(data, plateindex=""):
    """Extract the sliced G-code from an Orca ``.gcode.3mf`` bundle."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception as exc:
        raise UploadError("Could not read the .gcode.3mf bundle: %s" % exc)
    with archive:
        names = archive.namelist()
        chosen = ""
        if plateindex:
            try:
                wanted = "Metadata/plate_%d.gcode" % int(plateindex)
            except (TypeError, ValueError):
                wanted = ""
            if wanted and wanted in names:
                chosen = wanted
        if not chosen:
            plates = sorted(
                name for name in names
                if re.match(r"^Metadata/plate_\d+\.gcode$", name))
            if plates:
                chosen = plates[0]
        if not chosen:
            gcodes = sorted(
                name for name in names if name.lower().endswith(".gcode"))
            if gcodes:
                chosen = gcodes[0]
        if not chosen:
            raise UploadError(
                "The .gcode.3mf bundle did not contain a G-code file.")
        info = archive.getinfo(chosen)
        if info.file_size > BRIDGE_MAX_UPLOAD:
            raise UploadError(
                "The G-code inside the .gcode.3mf bundle is larger than the "
                "bridge limit (%d MB)." % (BRIDGE_MAX_UPLOAD // (1024 * 1024)))
        try:
            return archive.read(chosen)
        except Exception as exc:
            raise UploadError(
                "Could not extract the G-code from the .gcode.3mf bundle: %s"
                % exc)


def _bridge_bind_error(exc, port):
    if isinstance(exc, PermissionError) or "permission" in str(exc).lower():
        return (
            "OrcaSlicer blocked the local bridge from opening port %d. "
            "Re-enable the plugin and approve its network permission." % port)
    errno = getattr(exc, "errno", None)
    if errno in (48, 98, 10048):
        return (
            "Port %d is already in use. Close whatever is using it, then "
            "reopen the Anycubic Cloud tab." % port)
    return "The local bridge could not start: %s" % (str(exc) or "unknown error")


class _BridgeHandler(BaseHTTPRequestHandler):
    """Minimal OctoPrint REST surface used by OrcaSlicer's print-host upload."""

    server_version = "AnycubicBridge/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # The bridge is intentionally quiet; errors reach the dashboard.
        pass

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _error(self, status, message):
        self._send_json(status, {"error": str(message)})

    def _authorized(self):
        expected = str(getattr(self.server, "api_key", "") or "")
        if not expected:
            return True
        provided = str(self.headers.get("X-Api-Key", "") or "").strip()
        candidates = [
            expected,
            _derive_account_bridge_key(),
            _load_persistent_bridge_key(),
            _derive_bridge_api_key(),
        ]
        try:
            for cand in candidates:
                if cand and hmac.compare_digest(provided, cand):
                    return True
            return False
        except TypeError:
            return False

    def _send_text(self, status):
        body = (
            "<!doctype html><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width\">"
            "<title>Anycubic Cloud Workbench</title>"
            "<style>"
            "body{font:13.5px/1.5 'Segoe UI Variable','Segoe UI',system-ui,sans-serif;margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;color:#ededef;background:#1c1c1e}"
            ".box{background:#232325;border:1px solid #333337;border-radius:6px;padding:22px 26px;max-width:420px}"
            "h1{font-size:15px;margin:0 0 8px;color:#ededef}"
            "p{margin:0 0 8px;color:#b4b4ba;font-size:13px}"
            ".m{color:#4dd0c4;font-size:12px;margin-top:12px;font-weight:600}"
            "</style>"
            "<div class=box><h1>Envio recebido pela Anycubic Cloud</h1>"
            "<p>Abra a aba <b>Anycubic Cloud</b> na barra superior do OrcaSlicer para acompanhar a peça, câmera e controles.</p>"
            "<p class=m>Ponte local 127.0.0.1:5766 ativa</p></div>"
        ).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _require_auth(self):
        if self._authorized():
            return True
        accept = str(self.headers.get("Accept", "") or "").lower()
        if self.command == "GET" and "text/html" in accept:
            self._send_text(401)
        else:
            self._error(
                401,
                "Invalid API key. Copy the key from the Anycubic Cloud dashboard.")
        return False

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._require_auth():
            return
        if path == "/api/version":
            self._send_json(200, {
                "api": "0.1",
                "server": "1.0",
                "text": "OctoPrint 1.9.0 (Anycubic Cloud bridge)",
            })
            return
        self._error(404, "Not found.")

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._require_auth():
            return
        if path == "/api/files/local":
            self._upload()
            return
        self._error(404, "Not found.")

    def _upload(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._error(400, "Invalid Content-Length.")
            return
        if length <= 0:
            self._error(400, "The upload body is empty.")
            return
        if length > BRIDGE_MAX_UPLOAD:
            self._error(413, "The upload is larger than the bridge limit (%d MB)." % (
                BRIDGE_MAX_UPLOAD // (1024 * 1024)))
            return
        try:
            body = self.rfile.read(length)
        except Exception as exc:
            self._error(400, "Could not read the upload: %s" % exc)
            return
        if len(body) != length:
            self._error(400, "The upload was cut short.")
            return

        content_type = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in content_type.lower():
            self._error(415, "Expected multipart/form-data.")
            return
        fields = _parse_multipart_form(content_type, body)
        item = fields.get("file") or {}
        filename = os.path.basename(
            str(item.get("filename") or "").replace("\\", "/")).strip()
        data = item.get("data") or b""
        if not filename:
            self._error(400, "No file was included in the upload.")
            return
        bundle = filename.lower().endswith(".gcode.3mf")
        if not bundle and not filename.lower().endswith(WATCH_EXTENSIONS):
            self._error(
                400, "The bridge only accepts .gcode files (got %s)." % filename)
            return
        if not data:
            self._error(400, "That G-code file is empty.")
            return
        bundle_bytes = None
        bundle_name = None
        if bundle:
            bundle_bytes = data
            bundle_name = filename
            try:
                data = _gcode_from_3mf(
                    data, _field_value(fields, "plateindex"))
            except UploadError as exc:
                self._error(400, str(exc))
                return
            filename = filename[:-4]
            if not data:
                self._error(400, "The .gcode.3mf bundle contained an empty G-code file.")
                return

        print_it = _field_value(fields, "print").lower() in (
            "true", "1", "yes", "on")
        confirm_mode = bool(_get_wb_print_prefs().get("confirm_before_print", True))
        if print_it:
            if confirm_mode:
                ok, message = print_preflight_for_dialog()
            else:
                ok, message = print_preflight(refresh=True)
            if not ok:
                self._error(409, message)
                return

        if not _begin_upload():
            self._error(409, "An upload is already in progress.")
            return

        bridge = getattr(self.server, "bridge", None)
        try:
            STATE.set_upload({
                "name": filename, "phase": "upload", "percent": 0,
                "done": False, "ok": None, "message": "", "file_id": None,
            })

            def progress(phase, percent):
                STATE.patch_upload(
                    name=filename, phase=phase, percent=round(percent, 1),
                    done=False, ok=None, message="", file_id=None)
                if bridge is not None and phase in ("upload", "claim"):
                    with bridge.lock:
                        bridge.last_job = filename

            gcode_meta = _parse_gcode_metadata(data) if print_it else None
            if isinstance(gcode_meta, dict) and gcode_meta.get("thumbnail"):
                try:
                    _wb_remember_thumb(filename, gcode_meta.get("thumbnail"), persist=True)
                except Exception:
                    pass
            result = upload_gcode_bytes(data, filename, progress, bundle_bytes=bundle_bytes, bundle_name=bundle_name)
            confirm_mode = bool(_get_wb_print_prefs().get("confirm_before_print", True))
            if print_it and confirm_mode:
                with STATE.lock:
                    cur_printer = dict(STATE.printer or {})
                STATE.set_pending_print({
                    "file_id": result["file_id"],
                    "name": result["name"],
                    "printer_id": cur_printer.get("id"),
                    "printer_name": cur_printer.get("name") or "Anycubic Kobra X",
                    "meta": gcode_meta or {},
                    "popup_pending": True,
                    "created_ts": _now(),
                })
                def _open_popup_now():
                    time.sleep(0.15)
                    pend = STATE.claim_pending_popup()
                    if pend is not None:
                        if not _show_start_print_dialog(pend, page=_active_page_ref):
                            # Restore popup_pending so tab poll catches it if UI call failed
                            pend["popup_pending"] = True
                            STATE.set_pending_print(pend)
                threading.Thread(
                    target=_open_popup_now,
                    name="anycubic-open-start-popup",
                    daemon=True,
                ).start()
                message = "Arquivo %s enviado. Confirme canais e calibrações para iniciar." % result["name"]
            elif print_it:
                STATE.patch_upload(
                    name=result["name"], phase="start", percent=100,
                    done=False, ok=None, message="", file_id=result["file_id"])
                ok, message = start_print(result["file_id"])
                if not ok:
                    raise UploadError(
                        "Uploaded %s (cloud file #%s), but the print did not "
                        "start: %s" % (
                            result["name"], result["file_id"], message))
                message = "Uploaded %s and started printing (cloud file #%s)." % (
                    result["name"], result["file_id"])
            else:
                message = "Uploaded %s to Anycubic Cloud (file #%s)." % (
                    result["name"], result["file_id"])
            STATE.patch_upload(
                name=result["name"], phase="done", percent=100, done=True,
                ok=True, message=message, file_id=result["file_id"])
            if bridge is not None:
                with bridge.lock:
                    bridge.last_job = result["name"]
                    bridge.last_error = ""
            self._send_json(201, {
                "done": True,
                "files": {"local": {
                    "name": result["name"],
                    "origin": "local",
                    "path": result["name"],
                }},
            })
        except Exception as exc:
            message = str(exc) or "Upload failed."
            STATE.patch_upload(
                name=filename, phase="error", percent=0, done=True,
                ok=False, message=message, file_id=None)
            STATE.set_notice(message, error=True)
            if bridge is not None:
                with bridge.lock:
                    bridge.last_error = message
            self._error(500, message)
        finally:
            _end_upload()


class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), which performs a
        # reverse-DNS lookup. The bridge is loopback-only, and that lookup can
        # stall or be blocked by the host's socket audit hook.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class BridgeService:
    """Run the loopback OctoPrint-compatible server in a daemon thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.server = None
        self.thread = None
        self.port = BRIDGE_PORT
        self.error = ""
        self.error_ts = 0.0
        self.stopping = False
        self.last_job = ""
        self.last_error = ""

    def start(self, port=None):
        wanted = BRIDGE_PORT if port is None else int(port)
        with self.lock:
            if self.server is not None:
                return True
            if self.thread is not None and self.thread.is_alive():
                return True
            if self.error and (_now() - self.error_ts) < BRIDGE_RETRY_SECONDS:
                return False
            self.error = ""
            self.stopping = False
            self.port = wanted
            thread = threading.Thread(
                target=self._serve, args=(wanted, bridge_api_key()),
                name="anycubic-bridge", daemon=True)
            self.thread = thread
        thread.start()
        return True

    def _serve(self, port, api_key):
        server = None
        try:
            server = _BridgeHTTPServer((BRIDGE_HOST, port), _BridgeHandler)
            server.api_key = api_key
            server.bridge = self
            with self.lock:
                if self.stopping:
                    server.server_close()
                    self.thread = None
                    return
                self.server = server
                self.port = int(server.server_address[1])
                self.error = ""
            server.serve_forever(poll_interval=0.25)
        except Exception as exc:
            with self.lock:
                self.error = _bridge_bind_error(exc, port)
                self.error_ts = _now()
                self.server = None
        finally:
            if server is not None:
                try:
                    server.server_close()
                except Exception:
                    pass
            with self.lock:
                if self.server is server:
                    self.server = None
                self.thread = None

    def stop(self):
        with self.lock:
            self.stopping = True
            server = self.server
            self.server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

    def status(self):
        with self.lock:
            return {
                "running": self.server is not None,
                "host": BRIDGE_HOST,
                "port": self.port,
                "error": self.error,
                "last_job": self.last_job,
                "last_error": self.last_error,
            }


BRIDGE = BridgeService()


def start_bridge():
    """Start the loopback bridge once; safe to call on every poll."""
    try:
        return BRIDGE.start()
    except Exception as exc:
        with BRIDGE.lock:
            BRIDGE.error = "The local bridge could not start: %s" % exc
            BRIDGE.error_ts = _now()
        return False


def stop_bridge():
    try:
        BRIDGE.stop()
    except Exception:
        pass


def bridge_status():
    status = BRIDGE.status()
    with STATE.lock:
        status["api_key"] = STATE.bridge_api_key
    return status


# ============================================================================
# Print controls: pause / resume / stop (orders 2 / 3 / 4)
# ============================================================================

_control_lock = threading.Lock()
_control_in_flight = False


def _control_body(action, project_id, printer_id):
    return {
        "order_id": CONTROL_ORDERS[action],
        "printer_id": int(printer_id),
        "project_id": int(project_id),
        "data": None,
        "ams_info": None,
        "settings": None,
    }


def control_print(action, confirmed=False):
    """Pause, resume or stop the active print task. Returns ``(ok, message)``.

    The active project is re-read immediately before the order is sent, so a
    stale dashboard cannot pause or stop a job that has already finished.
    ``confirmed`` must be true: the caller is expected to have shown the user
    an irreversible-action prompt.
    """
    global _control_in_flight

    action = str(action or "").strip().lower()
    if action not in CONTROL_ORDERS:
        return False, "Unknown print control: %s" % action
    if not confirmed:
        return False, "Print controls require confirmation. Nothing was sent."

    with STATE.lock:
        printer = dict(STATE.printer or {})
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
    if not logged_in or not token:
        return False, "Sign in before controlling a print."
    printer_id = printer.get("id")
    if not printer_id:
        return False, "Select a printer before controlling a print."
    device_status = _as_int(printer.get("device_status"))
    if device_status is not None and device_status != 1:
        return False, "The printer is offline on Anycubic Cloud."

    with _control_lock:
        if _control_in_flight:
            return False, "Another print control is already being sent."
        _control_in_flight = True
    try:
        try:
            projects = get_projects()
        except Exception as exc:
            return False, "Could not check the current job: %s" % exc

        project = find_active_project(projects, printer_id)
        if project is None and action == "stop":
            # During early start / purging / calibrating, cloud may report a non-terminal status outside {1,4,5,6,7}
            for cand in projects or []:
                if _project_for_printer(cand, printer_id) and _project_status(cand) not in (2, 3):
                    project = cand
                    break
        if project is None and action == "stop":
            with STATE.lock:
                cached_p = dict(STATE.project) if isinstance(STATE.project, dict) else None
            if cached_p and cached_p.get("id"):
                project = cached_p
        if project is None:
            return False, "Nenhuma impressão ativa encontrada nesta impressora."
        project_id = _as_int(project.get("id"))
        if project_id is None:
            return False, "A nuvem não retornou o ID da tarefa ativa."

        status = _project_status(project)
        paused = _project_paused(project)
        if action in ("pause", "resume") and status != PAUSE_RESUME_PROJECT_STATE:
            return False, "Pausar e retomar só funcionam quando a impressão já começou."
        if action == "pause" and paused:
            return False, "A impressão já está pausada."
        if action == "resume" and not paused:
            return False, "A impressão não está pausada."

        body = _control_body(action, project_id, printer_id)
        try:
            resp = _http_json("POST", SEND_ORDER_PATH, body, token=token, timeout=30)
        except Exception as exc:
            return False, "%s falhou: %s" % (CONTROL_VERBS[action], exc)
        if resp.get("code") != 1 and action == "stop":
            # Retry stop with explicit taskid data payload for newer Kobra X firmware
            alt_body = dict(body)
            alt_body["data"] = {"taskid": str(project_id)}
            try:
                resp2 = _http_json("POST", SEND_ORDER_PATH, alt_body, token=token, timeout=30)
                if resp2.get("code") == 1:
                    resp = resp2
            except Exception:
                pass
        if resp.get("code") != 1:
            return False, "A impressora rejeitou o comando (%s): %s" % (
                action, resp.get("msg") or "código %s" % resp.get("code"))

        # Patch the cache immediately so the dashboard reflects the command
        # without waiting for the next HTTP refresh.
        with STATE.lock:
            current = STATE.project
            if action == "stop":
                _clear_print_started_ts(printer.get("id"))
                STATE.project = None
                STATE.print_payload = None
                STATE.project_ts = _now()
            elif isinstance(current, dict) and _as_int(current.get("id")) == project_id:
                current = dict(current)
                current["pause"] = 1 if action == "pause" else 0
                STATE.project = current
                STATE.project_ts = _now()
            STATE.project_error = ""

        name = printer.get("name") or "a impressora"
        messages = {
            "pause": "Pausa solicitada em %s." % name,
            "resume": "Retomada solicitada em %s." % name,
            "stop": "Cancelamento enviado para %s." % name,
        }
        return True, messages[action]
    finally:
        with _control_lock:
            _control_in_flight = False



# ============================================================================
# Workbench Extensions: Printer controls (axis/home/temp/fan/speed/light/feed)
# ============================================================================
_wb_cmd_lock = threading.Lock()
_wb_light_on = False
_wb_light_type = None
_wb_speed_mode = 2
_wb_fan_pct = None
_wb_mqtt_temp = None
_wb_mqtt_temp_ts = 0.0
_wb_mqtt_fan = None
_wb_mqtt_light = None
_wb_mqtt_mcb = None
_wb_slot_overrides = {}  # slot_index -> {"rgb": [r,g,b], "material": str, "ts": float}
_wb_print_started_ts = 0.0
_wb_print_started_by_printer = {}  # str(printer_id) -> float
_wb_last_started_name = ""
_wb_last_started_slots = None


def _get_print_started_ts(printer_id=None):
    pid = printer_id
    if pid is None:
        with STATE.lock:
            pid = (STATE.printer or {}).get("id")
    if pid is None:
        return 0.0
    return float(_wb_print_started_by_printer.get(str(pid), 0.0) or 0.0)


def _set_print_started_ts(printer_id, ts=None):
    global _wb_print_started_ts
    now_ts = float(ts) if ts is not None else _now()
    if printer_id is not None:
        _wb_print_started_by_printer[str(printer_id)] = now_ts
    _wb_print_started_ts = now_ts


def _clear_print_started_ts(printer_id=None):
    global _wb_print_started_ts
    pid = printer_id
    if pid is None:
        with STATE.lock:
            pid = (STATE.printer or {}).get("id")
    if pid is not None:
        _wb_print_started_by_printer.pop(str(pid), None)
    _wb_print_started_ts = 0.0
_wb_printer_refresh_ts = 0.0
_active_page_ref = None
_start_print_win_ref = None
def _wb_prefs_path():
    return os.path.join(_get_data_dir(), "wb_prefs.json")


WB_PREFS_PATH = os.path.join(PLUGIN_DIR, "wb_prefs.json")
_wb_prefs_lock = threading.Lock()
_wb_print_prefs = None
_wb_prefs_loaded_from_disk = False
_wb_prefs_dirty_for_config = False

PLATE_LABELS = {
    "Textured PEI Plate": "PEI Texturizada",
    "Cool Plate": "Low-Temp / Fria",
    "Smooth PEI Plate": "PEI Lisa / Transfer",
    "High Temp Plate": "Placa Lisa / Alta Temp.",
}


def _default_wb_print_prefs():
    return {
        "plate_type": "Textured PEI Plate",
        "last_calibrated_plate": "Textured PEI Plate",
        "nozzle_id": "0.4_hardened",
        "nozzle_label": "0.4mm Aço end.",
        "auto_leveling": False,
        "vibration_compensation": False,
        "flow_calibration": False,
        "camera_timelapse": False,
        "confirm_before_print": True,
        "save_to_cloud": False,
        "calib_pid": False,
        "calib_noise": False,
        "ai_spaghetti": False,
        "ai_foreign": False,
        "assist_runout": True,
        "assist_clog": True,
        "assist_auto_feed": False,
        "assist_belt": True,
        "language": "pt",
        "theme": "dark",
    }


_PRINTER_HW_KEYS = ("plate_type", "last_calibrated_plate", "nozzle_id", "nozzle_label")


def _current_printer_id():
    with STATE.lock:
        pr = STATE.printer or {}
        pid = pr.get("id")
    return str(pid).strip() if pid is not None else ""


def _set_wb_hw_pref_locked(pid, updates):
    """Store per-printer hardware prefs (plate/nozzle) isolated by printer ID."""
    if pid:
        pp_map = _wb_print_prefs.setdefault("per_printer", {})
        entry = pp_map.setdefault(pid, {})
        for k, v in updates.items():
            entry[k] = v
    else:
        for k, v in updates.items():
            _wb_print_prefs[k] = v


def _get_wb_print_prefs():
    global _wb_print_prefs, _wb_prefs_loaded_from_disk
    pid = _current_printer_id()
    with _wb_prefs_lock:
        if _wb_print_prefs is None:
            prefs = _default_wb_print_prefs()
            prefs["per_printer"] = {}
            try:
                ppath = _wb_prefs_path()
                if os.path.exists(ppath):
                    with open(ppath, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        prefs.update({k: loaded[k] for k in prefs if k != "per_printer" and k in loaded})
                        if isinstance(loaded.get("per_printer"), dict):
                            prefs["per_printer"] = {
                                str(k): dict(v) for k, v in loaded["per_printer"].items()
                                if isinstance(v, dict)
                            }
                        _wb_prefs_loaded_from_disk = True
            except Exception:
                pass
            _wb_print_prefs = prefs
        out = {k: v for k, v in _wb_print_prefs.items() if k != "per_printer"}
        if pid:
            entry = (_wb_print_prefs.get("per_printer") or {}).get(pid)
            if isinstance(entry, dict):
                for k in _PRINTER_HW_KEYS:
                    if k in entry:
                        out[k] = entry[k]
    out["plate_label"] = PLATE_LABELS.get(out.get("plate_type"), out.get("plate_type") or "PEI Texturizada")
    out["plate_changed"] = out.get("plate_type") != out.get("last_calibrated_plate")
    return out


def _save_wb_print_prefs_locked():
    global _wb_prefs_dirty_for_config, _wb_prefs_loaded_from_disk
    _wb_prefs_dirty_for_config = True
    _wb_prefs_loaded_from_disk = True
    try:
        ppath = _wb_prefs_path()
        os.makedirs(os.path.dirname(ppath), exist_ok=True)
        with open(ppath, "w", encoding="utf-8") as f:
            json.dump(_wb_print_prefs, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _on_print_started_prefs():
    prefs = _get_wb_print_prefs()
    pid = _current_printer_id()
    if prefs.get("auto_leveling"):
        with _wb_prefs_lock:
            _set_wb_hw_pref_locked(pid, {"last_calibrated_plate": prefs.get("plate_type", "Textured PEI Plate")})
            _save_wb_print_prefs_locked()


def wb_set_print_prefs(payload):
    cur_before = _get_wb_print_prefs()
    if not isinstance(payload, dict):
        return False, "Dados inválidos."
    pid = _current_printer_id()
    section = str(payload.get("_section") or "")
    auto_triggered = False
    auto_feed_changed = None
    plate_material_val = None
    nozzle_hw_val = None
    with _wb_prefs_lock:
        hw_updates = {}
        plate_type = payload.get("plate_type")
        if plate_type is not None and plate_type in PLATE_LABELS:
            old_plate = cur_before.get("plate_type")
            hw_updates["plate_type"] = plate_type
            plate_map = {"Textured PEI Plate": 1, "Smooth PEI Plate": 2, "High Temp Plate": 2, "Cool Plate": 3}
            plate_material_val = plate_map.get(plate_type, 1)
            want_auto = bool(payload.get("run_auto_level", False))
            if want_auto and plate_type != cur_before.get("last_calibrated_plate") and plate_type != old_plate:
                _wb_print_prefs["auto_leveling"] = True
                auto_triggered = True
            elif not want_auto:
                # User confirmed plate is already calibrated on the machine
                hw_updates["last_calibrated_plate"] = plate_type
        if payload.get("nozzle_id") is not None:
            nid = str(payload["nozzle_id"])
            hw_updates["nozzle_id"] = nid
            # Parse diameter & material (1=brass, 2=hardened steel)
            parts = nid.split("_")
            try:
                diam = float(parts[0])
            except Exception:
                diam = 0.4
            mat = 2 if ("hardened" in nid or "steel" in nid) else 1
            nozzle_hw_val = {"diameter": diam, "material": mat}
        if payload.get("nozzle_label") is not None:
            hw_updates["nozzle_label"] = str(payload["nozzle_label"])
        if hw_updates:
            _set_wb_hw_pref_locked(pid, hw_updates)
        if payload.get("language") is not None:
            lang_val = str(payload["language"]).strip().lower()
            if lang_val in ("pt", "en", "es", "de", "fr", "it", "zh", "ru", "ja"):
                _wb_print_prefs["language"] = lang_val
        if payload.get("theme") is not None:
            theme_val = str(payload["theme"]).strip().lower()
            if theme_val in ("dark", "light"):
                _wb_print_prefs["theme"] = theme_val
        bool_keys = (
            "auto_leveling", "vibration_compensation", "flow_calibration",
            "confirm_before_print", "save_to_cloud",
            "calib_pid", "calib_noise",
            "ai_spaghetti", "ai_foreign",
            "assist_runout", "assist_clog", "assist_auto_feed", "assist_belt",
        )
        for bk in bool_keys:
            if bk in payload and payload[bk] is not None:
                new_val = bool(payload[bk])
                if bk == "assist_auto_feed" and new_val != _wb_print_prefs.get("assist_auto_feed"):
                    auto_feed_changed = new_val
                _wb_print_prefs[bk] = new_val
        _save_wb_print_prefs_locked()
        prefs_snap = dict(_wb_print_prefs)
        if pid:
            entry = (_wb_print_prefs.get("per_printer") or {}).get(pid)
            if isinstance(entry, dict):
                prefs_snap.update({k: entry[k] for k in _PRINTER_HW_KEYS if k in entry})
        cur_plate = PLATE_LABELS.get(prefs_snap.get("plate_type"), prefs_snap.get("plate_type"))

    if section == "language":
        lang_now = prefs_snap.get("language", "pt")
        _lang_msgs = {
            "pt": "Idioma alterado para Português (BR).",
            "en": "Language changed to English.",
            "es": "Idioma cambiado a Español.",
            "de": "Sprache auf Deutsch geändert.",
            "fr": "Langue changée en Français.",
            "it": "Lingua cambiata in Italiano.",
            "zh": "语言已切换为简体中文。",
            "ru": "Язык изменён на Русский.",
            "ja": "言語を日本語に変更しました。",
        }
        return True, _lang_msgs.get(lang_now, "Language updated.")
    if section == "theme":
        return True, ""

    with STATE.lock:
        printer_snap = dict(STATE.printer or {})
    hcc = _as_int(printer_snap.get("head_channel_count")) or 4
    idle_now = not _print_in_progress()

    # 1. Print Assist -> order 1253 (assistant_settings) + order 1212 (auto_feed)
    if section == "assist":
        assist_items = [
            {"option": 0, "value": 1 if prefs_snap.get("assist_belt") else 0},
            {"option": 3, "value": 1 if prefs_snap.get("assist_runout") else 0},
            {"option": 4, "value": 1 if prefs_snap.get("assist_clog") else 0},
        ]
        ok_a, msg_a = _send_wb_order(
            1253,
            data={"assistant_settings": assist_items},
            use_project=False,
            str_order_id=False,
        )
        if auto_feed_changed is not None:
            _send_box_order(1212, {"auto_feed": 1 if auto_feed_changed else 0})
        if ok_a:
            return True, "Assistência de impressão enviada para a Kobra X."
        return True, "Assistência salva localmente (nuvem: %s)." % msg_a

    # 2. AI Detection -> order 1243 (ai_settings)
    if section == "ai":
        sp = bool(prefs_snap.get("ai_spaghetti"))
        fo = bool(prefs_snap.get("ai_foreign"))
        status_bits = (1 if sp else 0) | (2 if fo else 0)
        has_img = sp or fo
        ai_payload = {
            "ai_settings": {
                "status": status_bits,
                "type": 2 if has_img else 1,
                "count": 60 if has_img else 1,
                "sensitivity_level": [2 if fo else 0, 2 if sp else 0, 0],
                "notice_type": [0, 1 if sp else 0, 0],
            }
        }
        ok_ai, msg_ai = _send_wb_order(1243, data=ai_payload, use_project=False, str_order_id=False)
        if ok_ai:
            return True, "Detecção de IA aplicada na Kobra X."
        return True, "Detecção de IA salva para a próxima impressão (nuvem: %s)." % msg_ai

    # 3. Standalone Calibration -> order 1259 (calibration_start)
    if section == "calib":
        targets = []
        if prefs_snap.get("calib_pid"):
            targets.append("pid_calibration")
        if prefs_snap.get("vibration_compensation"):
            targets.append("shaper_calibration")
        if prefs_snap.get("auto_leveling"):
            targets.append("auto_leveling")
        if prefs_snap.get("calib_noise"):
            targets.append("active_noise_reduction")
        if not targets:
            return True, "Nenhuma calibração selecionada."
        if idle_now:
            ok_c, msg_c = _send_wb_order(
                1259,
                data={"target_items": targets},
                use_project=False,
                str_order_id=False,
            )
            if ok_c:
                return True, "Calibração iniciada na Kobra X (%d rotina(s))." % len(targets)
            return False, "Erro ao iniciar calibração: %s" % msg_c
        return True, "Calibração programada para a próxima impressão (impressora ocupada)."

    # 4. Build Plate -> order 1253 (hotbed_settings) + optional immediate auto_leveling (1259)
    if section == "plate" and plate_material_val is not None:
        ok_p, msg_p = _send_wb_order(
            1253,
            data={"hotbed_settings": {"material": plate_material_val}, "head_channel_count": hcc},
            use_project=False,
            str_order_id=False,
        )
        if auto_triggered and idle_now:
            ok_lvl, _ = _send_wb_order(
                1259,
                data={"target_items": ["auto_leveling"]},
                use_project=False,
                str_order_id=False,
            )
            if ok_lvl:
                with _wb_prefs_lock:
                    _set_wb_hw_pref_locked(pid, {"last_calibrated_plate": prefs_snap.get("plate_type")})
                    _save_wb_print_prefs_locked()
                return True, "Placa alterada para %s e Auto Leveling iniciado na Kobra X!" % cur_plate
        if ok_p:
            if auto_triggered:
                return True, "Placa %s aplicada na Kobra X — Auto Leveling marcado para a próxima impressão." % cur_plate
            return True, "Placa %s aplicada na Kobra X." % cur_plate
        return True, "Placa salva localmente: %s (nuvem: %s)." % (cur_plate, msg_p)

    # 5. Nozzle -> order 1253 (hardware_settings)
    if section == "nozzle" and nozzle_hw_val is not None:
        ok_n, msg_n = _send_wb_order(
            1253,
            data={"hardware_settings": nozzle_hw_val, "head_channel_count": hcc},
            use_project=False,
            str_order_id=False,
        )
        cur_nozzle = prefs_snap.get("nozzle_label") or "0.4mm Aço end."
        if ok_n:
            return True, "Bico atualizado na Kobra X: %s." % cur_nozzle
        return True, "Bico salvo localmente: %s (nuvem: %s)." % (cur_nozzle, msg_n)

    # Fallback auto_feed push if changed outside section
    if auto_feed_changed is not None:
        try:
            _send_box_order(1212, {"auto_feed": 1 if auto_feed_changed else 0})
        except Exception:
            pass
    if auto_triggered:
        return True, "Placa alterada para %s — Auto Leveling ativado para a próxima impressão." % cur_plate
    return True, "Configurações salvas."


def _parse_json_str(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def _valid_slot_idx(val):
    iv = _as_int(val)
    return iv if (iv is not None and 0 <= iv < 8) else None


def _extract_printing_slots(project, slice_param=None):
    """Return sorted unique 0-based ACE slot indices mapped to the active print."""
    found = []
    sources = []
    if isinstance(project, dict):
        sources.append(project)
        sources.append(_project_settings(project))
        for k in ("ams_box_mapping", "multi_color_mapping", "filament_mapping"):
            raw = project.get(k)
            if isinstance(raw, str) and raw.strip().startswith(("[", "{")):
                try:
                    sources.append(json.loads(raw))
                except Exception:
                    pass
            elif isinstance(raw, (list, dict)):
                sources.append(raw)
    if isinstance(slice_param, dict) and slice_param:
        sources.append(slice_param)

    for src in sources:
        for obj in _walk(src):
            if isinstance(obj, dict):
                # ams_box_mapping items: {"paint_index": 0, "ams_index": 2, ...}
                if "ams_index" in obj and ("paint_index" in obj or "ams_box_id" in obj or "box_id" in obj):
                    idx = _valid_slot_idx(obj.get("ams_index"))
                    if idx is not None and idx not in found:
                        found.append(idx)
    return sorted(found)


def _extract_filaments(printer, slice_param, mqtt_mcb=None, print_payload=None,
                       status_payload=None, project=None, printing=False):
    """Extract the 4 real filament slots from multi_color_box or color array."""
    slot_keys = (
        "feeding_slot", "loaded_slot", "curr_slot", "current_slot",
        "active_slot", "cur_slot", "slot_index", "extruder_slot",
    )
    loaded_slot = None
    for payload in (mqtt_mcb, print_payload, status_payload):
        if payload is None:
            continue
        cand = _valid_slot_idx(_find([payload], slot_keys))
        if cand is not None:
            loaded_slot = cand
            break

    # Check 1-based channel_no from live stage, print_payload, status_payload, or mqtt_mcb
    if loaded_slot is None and isinstance(_wb_stage_current, dict):
        ch = _as_int((_wb_stage_current.get("params") or {}).get("channel_no"))
        if ch is not None and 1 <= ch <= 8:
            loaded_slot = ch - 1
    if loaded_slot is None:
        for payload in (mqtt_mcb, print_payload, status_payload):
            if payload is None:
                continue
            ch = _as_int(_find([payload], ["channel_no"]))
            if ch is not None and 1 <= ch <= 8:
                loaded_slot = ch - 1
                break

    printing_slots = _extract_printing_slots(project, slice_param) if printing else []
    if printing and not printing_slots and isinstance(_wb_last_started_slots, dict):
        if str(_wb_last_started_slots.get("printer_id")) == str(printer.get("id")):
            printing_slots = list(_wb_last_started_slots.get("slots") or [])

    # Check if live MQTT multiColorBox/report carries fresher box/slot entries WITH slots
    mqtt_boxes = None
    if isinstance(mqtt_mcb, dict):
        cand_boxes = _find([mqtt_mcb], ["multi_color_box"])
        if isinstance(cand_boxes, list) and cand_boxes:
            if isinstance(cand_boxes[0], dict) and cand_boxes[0].get("slots"):
                mqtt_boxes = cand_boxes

    boxes = mqtt_boxes or printer.get("multi_color_box")
    if isinstance(boxes, list) and boxes:
        raw_slots = []
        for b_idx, b_item in enumerate(boxes[:2]):
            if not isinstance(b_item, dict):
                continue
            if loaded_slot is None:
                ls = _valid_slot_idx(b_item.get("loaded_slot"))
                if ls is not None:
                    loaded_slot = ls if ls >= b_idx * 4 else (b_idx * 4 + ls)
            b_slots = b_item.get("slots") or []
            for k_sub in range(4):
                raw_slots.append(b_slots[k_sub] if k_sub < len(b_slots) and isinstance(b_slots[k_sub], dict) else {})
        total_slots = max(4, min(8, len(raw_slots)))
        # If cloud omitted ams_box_mapping & loaded_slot, match single/unique extruder_colour RGB to closest loaded spool
        if printing and not printing_slots and isinstance(slice_param, dict):
            ext_cols = slice_param.get("extruder_colour")
            if isinstance(ext_cols, list):
                matched = []
                for ec in ext_cols:
                    if not (isinstance(ec, list) and len(ec) >= 3):
                        continue
                    best_i, best_d = None, 999999.0
                    for s_idx in range(total_slots):
                        s_obj = raw_slots[s_idx] if s_idx < len(raw_slots) and isinstance(raw_slots[s_idx], dict) else {}
                        s_rgb = s_obj.get("color")
                        s_st = _as_int(s_obj.get("status"))
                        if not (isinstance(s_rgb, list) and len(s_rgb) >= 3) or s_st == 4 or s_rgb[0] < 0:
                            continue
                        d = ((ec[0] - s_rgb[0]) ** 2 + (ec[1] - s_rgb[1]) ** 2 + (ec[2] - s_rgb[2]) ** 2) ** 0.5
                        if d < best_d:
                            best_d, best_i = d, s_idx
                    if best_i is not None and best_d <= 90.0 and best_i not in matched:
                        matched.append(best_i)
                if matched:
                    printing_slots = matched
        if loaded_slot is None and printing and len(printing_slots) == 1:
            loaded_slot = printing_slots[0]
        slots = []
        now_ts = _now()
        for idx in range(total_slots):
            s = raw_slots[idx] if idx < len(raw_slots) and isinstance(raw_slots[idx], dict) else {}
            rgb = s.get("color")
            if not (isinstance(rgb, list) and len(rgb) >= 3):
                rgb = [140, 140, 140]
            status = _as_int(s.get("status"))
            # status 5 = loaded/present, 4 = empty/unloaded
            empty = (status == 4) or (not s) or (rgb[0] < 0)
            mat = (s.get("type") or "").strip() if not empty else ""
            rgb_out = [int(rgb[0]), int(rgb[1]), int(rgb[2])] if not empty else None
            mat_out = mat or ("Vazio" if empty else "PLA")

            # Protect recently saved slot color/material from stale Anycubic Cloud REST cache
            ov = _wb_slot_overrides.get(idx)
            if isinstance(ov, dict):
                if (not empty) and rgb_out == ov.get("rgb") and mat_out == ov.get("material"):
                    _wb_slot_overrides.pop(idx, None)
                elif (now_ts - float(ov.get("ts") or 0.0)) < 25.0:
                    rgb_out = list(ov["rgb"])
                    mat_out = ov["material"]
                    empty = False
                else:
                    _wb_slot_overrides.pop(idx, None)

            slots.append({
                "index": idx,
                "number": idx + 1,
                "rgb": rgb_out,
                "material": mat_out,
                "empty": empty,
                "active": (loaded_slot == idx) and not empty,
                "in_job": (idx in printing_slots) and not empty,
            })
        ace_boxes = []
        for b_idx, b_item in enumerate(boxes[:2]):
            if not isinstance(b_item, dict):
                continue
            ds = b_item.get("drying_status") if isinstance(b_item.get("drying_status"), dict) else None
            b_temp = _metric_float(b_item.get("temp"))
            has_dryer = (ds is not None) or (b_temp is not None and _as_int(b_item.get("id")) != -1)
            if has_dryer:
                d_st = _as_int((ds or {}).get("status")) or 0
                ace_boxes.append({
                    "index": b_idx,
                    "id": _as_int(b_item.get("id")) if _as_int(b_item.get("id")) is not None else b_idx,
                    "temp": round(b_temp, 1) if b_temp is not None else None,
                    "has_dryer": True,
                    "drying": {
                        "active": d_st == 1,
                        "target_temp": _as_int((ds or {}).get("target_temp")) or 45,
                        "duration": _as_int((ds or {}).get("duration")) or 240,
                        "remain_time": _as_int((ds or {}).get("remain_time")),
                    },
                })
        return {"loaded_slot": loaded_slot, "printing_slots": printing_slots, "slots": slots, "ace_boxes": ace_boxes}

    # Fallback from printer.color array
    colors = printer.get("color")
    if isinstance(colors, list) and colors:
        if loaded_slot is None and printing and len(printing_slots) == 1:
            loaded_slot = printing_slots[0]
        slots = []
        for idx in range(4):
            rgb = colors[idx] if idx < len(colors) else [-2, -2, -2]
            empty = not (isinstance(rgb, list) and len(rgb) >= 3 and rgb[0] >= 0)
            slots.append({
                "index": idx,
                "number": idx + 1,
                "rgb": [int(rgb[0]), int(rgb[1]), int(rgb[2])] if not empty else None,
                "material": "Vazio" if empty else "PLA",
                "empty": empty,
                "active": (loaded_slot == idx) and not empty,
                "in_job": (idx in printing_slots) and not empty,
            })
        ace_boxes = []
        for b_idx, b_item in enumerate(boxes[:2]):
            if not isinstance(b_item, dict):
                continue
            ds = b_item.get("drying_status") if isinstance(b_item.get("drying_status"), dict) else None
            b_temp = _metric_float(b_item.get("temp"))
            has_dryer = (ds is not None) or (b_temp is not None and _as_int(b_item.get("id")) != -1)
            if has_dryer:
                d_st = _as_int((ds or {}).get("status")) or 0
                ace_boxes.append({
                    "index": b_idx,
                    "id": _as_int(b_item.get("id")) if _as_int(b_item.get("id")) is not None else b_idx,
                    "temp": round(b_temp, 1) if b_temp is not None else None,
                    "has_dryer": True,
                    "drying": {
                        "active": d_st == 1,
                        "target_temp": _as_int((ds or {}).get("target_temp")) or 45,
                        "duration": _as_int((ds or {}).get("duration")) or 240,
                        "remain_time": _as_int((ds or {}).get("remain_time")),
                    },
                })
        return {"loaded_slot": loaded_slot, "printing_slots": printing_slots, "slots": slots, "ace_boxes": ace_boxes}
    return {"loaded_slot": None, "printing_slots": [], "slots": []}


def _extract_job_preview(project, slice_param, slice_result):
    if not isinstance(project, dict):
        return {}
    img_url = project.get("img") or ""
    used_g = None
    fu = slice_result.get("filament used [g]")
    if isinstance(fu, list):
        vals = [float(x) for x in fu if isinstance(x, (int, float)) and x > 0]
        if vals:
            used_g = round(sum(vals), 1)
    elif isinstance(fu, (int, float)) and fu > 0:
        used_g = round(float(fu), 1)

    bed_type = slice_param.get("curr_bed_type") or ""
    bed_map = {
        "Textured PEI Plate": "PEI Texturizada",
        "Smooth PEI Plate": "PEI Lisa",
        "High Temp Plate": "Placa Lisa / Alta Temp.",
        "Cool Plate": "Placa Fria",
    }
    nozzle_type = slice_param.get("nozzle_type") or ""
    nozzle_diam = slice_param.get("nozzle_diameter")
    diam_str = ""
    if isinstance(nozzle_diam, list) and nozzle_diam:
        diam_str = "%smm" % nozzle_diam[0]
    elif isinstance(nozzle_diam, (int, float)):
        diam_str = "%smm" % nozzle_diam
    nozzle_label = ""
    if diam_str:
        nozzle_label = diam_str + (" Aço End." if "hardened" in nozzle_type else "")

    return {
        "img": img_url,
        "used_g": used_g,
        "total_time": slice_result.get("print_time") or "",
        "model_size": slice_result.get("model_size") or "",
        "bed_type": bed_map.get(bed_type, bed_type),
        "nozzle_label": nozzle_label,
        "slice_nozzle_temp": _as_int(slice_param.get("temperature")),
        "slice_bed_temp": _as_int(slice_param.get("bed_temperature")),
        "slice_fan_min": (slice_param.get("fan_min_speed")[0]
                          if isinstance(slice_param.get("fan_min_speed"), list) and slice_param.get("fan_min_speed")
                          else None),
    }


def _send_wb_order(order_id, data=None, settings=None, use_project=False, str_order_id=True):
    """Send an authenticated Anycubic Cloud order to the selected printer."""
    with STATE.lock:
        printer = dict(STATE.printer or {})
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
        project = dict(STATE.project) if isinstance(STATE.project, dict) else None
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud primeiro."
    pid = printer.get("id")
    if not pid:
        return False, "Nenhuma impressora selecionada."
    ds = _as_int(printer.get("device_status"))
    if ds is not None and ds != 1:
        return False, "A impressora está offline na Anycubic Cloud."

    body = {
        "order_id": str(order_id) if str_order_id else int(order_id),
        "printer_id": int(pid),
    }
    if use_project:
        proj_id = _as_int(project.get("id")) if project else None
        if proj_id is None:
            try:
                active = find_active_project(get_projects(), pid)
                proj_id = _as_int(active.get("id")) if active else None
            except Exception:
                proj_id = None
        if proj_id is None:
            return False, "Nenhuma impressão ativa encontrada."
        body["project_id"] = int(proj_id)
        if settings is not None:
            body["data"] = {"settings": settings}
        else:
            body["data"] = data if data is not None else {}
    else:
        body["data"] = data

    with _wb_cmd_lock:
        try:
            resp = _http_json("POST", SEND_ORDER_PATH, body, token=token, timeout=20)
        except Exception as exc:
            return False, "Erro ao enviar comando: %s" % exc
    if resp.get("code") != 1:
        return False, resp.get("msg") or ("Comando rejeitado (código %s)" % resp.get("code"))
    return True, "OK"


def wb_move_axis(axis, move_type, distance=0):
    if _print_in_progress():
        return False, "Movimentação bloqueada durante impressão ativa."
    move_type = int(move_type)
    distance = int(distance or 0)
    # Official Workbench AXIS_MAP: 1=X, 2=Y, 3=Z, 4=XY, 5=XYZ (Home All)
    if str(axis).strip().lower() == "all":
        axis = 5
    else:
        axis = int(axis)

    ok, msg = _send_wb_order(
        201,
        data={"axis": axis, "move_type": move_type, "distance": 0 if move_type == 2 else distance},
        use_project=False,
        str_order_id=True,
    )
    if not ok:
        return False, msg
    if move_type == 2:
        names = {1: "X", 2: "Y", 3: "Z", 4: "X e Y", 5: "todos os eixos (X, Y e Z)"}
        return True, "Home de %s enviado." % names.get(axis, "eixo")
    ax_names = {1: "X", 2: "Y", 3: "Z"}
    sign = "+" if move_type == 1 else "-"
    return True, "Movendo %s %s%d mm." % (ax_names.get(axis, "eixo"), sign, distance)


def wb_unlock_motors():
    """Release / disable stepper motors for manual movement (official order 1213 turnOff)."""
    if _print_in_progress():
        return False, "Destravamento bloqueado durante impressão ativa."
    # Official Workbench http_turnOff -> order_id 1213
    ok, msg = _send_wb_order(
        1213,
        data={},
        use_project=False,
        str_order_id=False,
    )
    if ok:
        return True, "Motores destravados para movimento manual."
    # Fallback for older firmware variants
    ok2, msg2 = _send_wb_order(
        201,
        data={"axis": 4, "move_type": 3, "distance": 0},
        use_project=False,
        str_order_id=True,
    )
    if ok2:
        return True, "Motores destravados para movimento manual."
    return False, "Não foi possível destravar motores: %s" % (msg or msg2)


def wb_set_temperature(nozzle_temp=None, bed_temp=None):
    printing = _print_in_progress()
    if nozzle_temp is not None:
        nozzle_temp = max(0, min(300, int(nozzle_temp)))
    if bed_temp is not None:
        bed_temp = max(0, min(110, int(bed_temp)))

    if nozzle_temp is not None and bed_temp is not None:
        htype = 2
    elif nozzle_temp is not None:
        htype = 0
    else:
        htype = 1

    ok, msg = False, ""
    if printing:
        settings = {}
        if nozzle_temp is not None:
            settings["target_nozzle_temp"] = nozzle_temp
        if bed_temp is not None:
            settings["target_hotbed_temp"] = bed_temp
        ok, msg = _send_wb_order(6, settings=settings, use_project=True, str_order_id=False)

    if not ok:
        # Order 1216 (SET_TEMPERATURE) works both idle and as fallback during print
        ok, msg = _send_wb_order(
            1216,
            data={
                "type": htype,
                "target_nozzle_temp": int(nozzle_temp or 0),
                "target_hotbed_temp": int(bed_temp or 0),
            },
            use_project=False,
            str_order_id=True,
        )
    if not ok:
        return False, msg
    parts = []
    if nozzle_temp is not None:
        parts.append("Bocal %d°C" % nozzle_temp)
    if bed_temp is not None:
        parts.append("Mesa %d°C" % bed_temp)
    return True, "Temperatura definida: %s." % ", ".join(parts)


def wb_set_fan(pct):
    global _wb_fan_pct
    pct = max(0, min(100, int(pct)))
    ok, msg = False, ""
    if _print_in_progress():
        ok, msg = _send_wb_order(6, settings={"fan_speed_pct": pct}, use_project=True, str_order_id=False)
    if not ok:
        ok, msg = _send_wb_order(1221, data={"fan_speed_pct": pct}, use_project=False, str_order_id=True)
    if not ok:
        return False, msg
    _wb_fan_pct = pct
    return True, "Ventoinha ajustada para %d%%." % pct


def wb_set_speed_mode(mode):
    global _wb_speed_mode
    mode = max(1, min(3, int(mode)))
    if not _print_in_progress():
        return False, "Modo de velocidade só pode ser alterado durante uma impressão."
    ok, msg = _send_wb_order(6, settings={"print_speed_mode": mode}, use_project=True, str_order_id=False)
    if not ok:
        return False, msg
    _wb_speed_mode = mode
    labels = {1: "Silencioso", 2: "Padrão", 3: "Esporte"}
    return True, "Modo de velocidade: %s." % labels.get(mode, str(mode))


def wb_set_light(on):
    global _wb_light_on, _wb_light_type
    on = bool(on)
    with STATE.lock:
        pr = dict(STATE.printer or {})
    model_str = (str(pr.get("model") or "") + " " + str(pr.get("name") or "")).lower()
    # Use the exact light type reported by the printer over MQTT light/report when known
    if _wb_light_type in (1, 2, 3):
        light_types = (_wb_light_type,)
        send_all = False
    elif "s1" in model_str:
        # Cloud returns HTTP 200 even for unused types on S1, so send all 3 if type not yet reported
        light_types = (3, 2, 1)
        send_all = True
    else:
        light_types = (3, 1, 2)
        send_all = False
    ok, msg = False, ""
    for lt in light_types:
        r_ok, r_msg = _send_wb_order(
            1233,
            data={"type": lt, "status": 1 if on else 0, "brightness": 100 if on else 0},
            use_project=False,
            str_order_id=True,
        )
        if r_ok:
            ok, msg = True, r_msg
            if not send_all:
                break
        elif not ok:
            msg = r_msg
    if not ok:
        return False, msg
    _wb_light_on = on
    return True, "Luz da câmera %s." % ("ligada" if on else "desligada")


def _get_box_id(box_index=0):
    with STATE.lock:
        printer = dict(STATE.printer or {})
    boxes = printer.get("multi_color_box")
    if isinstance(boxes, list) and 0 <= box_index < len(boxes) and isinstance(boxes[box_index], dict):
        bid = _as_int(boxes[box_index].get("id"))
        if bid is not None:
            return bid
    return int(box_index)


def _send_box_order(order_id, box_payload, box_index=0):
    with STATE.lock:
        printer = dict(STATE.printer or {})
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud primeiro."
    pid = printer.get("id")
    if not pid:
        return False, "Nenhuma impressora selecionada."
    ds = _as_int(printer.get("device_status"))
    if ds is not None and ds != 1:
        return False, "A impressora está offline na Anycubic Cloud."

    box_id = _get_box_id(box_index)
    # Try reported box_id first (e.g. -1 on Kobra X built-in, 0 on ACE 1, 1 on ACE 2), fallback to box_index
    candidates = [box_id] if box_id == box_index else [box_id, int(box_index)]
    last_err = "Comando rejeitado."
    for bid in candidates:
        item = dict(box_payload)
        item["id"] = bid
        body = {
            "order_id": int(order_id),
            "printer_id": int(pid),
            "project_id": 0,
            "data": {"multi_color_box": [item]},
        }
        with _wb_cmd_lock:
            try:
                resp = _http_json("POST", SEND_ORDER_PATH, body, token=token, timeout=20)
            except Exception as exc:
                last_err = "Erro ao enviar comando: %s" % exc
                continue
        if resp.get("code") == 1:
            return True, "OK"
        last_err = resp.get("msg") or ("Comando rejeitado (código %s)" % resp.get("code"))
    return False, last_err


def wb_set_slot(slot_index, rgb, material="PLA"):
    slot_index = max(0, min(7, int(slot_index)))
    box_index = slot_index // 4
    local_idx = slot_index % 4
    if not (isinstance(rgb, list) and len(rgb) >= 3):
        return False, "Cor RGB inválida."
    rgb_clean = [max(0, min(255, int(rgb[0]))), max(0, min(255, int(rgb[1]))), max(0, min(255, int(rgb[2])))]
    material = str(material or "PLA").strip() or "PLA"
    ok, msg = _send_box_order(
        1211,
        {"slots": [{"color": rgb_clean, "index": local_idx, "type": material}]},
        box_index=box_index,
    )
    if not ok:
        return False, msg
    # Patch local cache & optimistic override immediately for instant UI feedback
    with STATE.lock:
        _wb_slot_overrides[slot_index] = {
            "rgb": list(rgb_clean),
            "material": material,
            "ts": _now(),
        }
        if isinstance(STATE.printer, dict):
            boxes = STATE.printer.get("multi_color_box")
            if isinstance(boxes, list) and box_index < len(boxes) and isinstance(boxes[box_index], dict):
                slots = boxes[box_index].get("slots")
                if isinstance(slots, list) and local_idx < len(slots) and isinstance(slots[local_idx], dict):
                    slots[local_idx]["color"] = rgb_clean
                    slots[local_idx]["type"] = material
                    if slots[local_idx].get("status") == 4:
                        slots[local_idx]["status"] = 5
    return True, "Canal %d atualizado (%s)." % (slot_index + 1, material)


def wb_extruder(action, slot_index=0):
    if _print_in_progress():
        return False, "Controle de extrusor bloqueado durante impressão ativa."
    action = str(action or "").lower()
    box_index = max(0, min(1, int(slot_index or 0) // 4))
    local_idx = max(0, min(3, int(slot_index or 0) % 4))
    if action == "feed":
        # Try Kobra X native extruder control (order 1261: operate_type=1, move_type=1 extrude) first
        ok1261, _ = _send_wb_order(
            1261,
            data={"operate_type": 1, "move_type": 1},
            use_project=False,
            str_order_id=False,
        )
        if ok1261:
            return True, "Extrudindo filamento no bico..."
        ftype = 1
        idx = local_idx
        label = "Carregando filamento (Canal %d)..." % (box_index * 4 + local_idx + 1)
    elif action == "retract":
        # Try Kobra X native extruder control (order 1261: operate_type=1, move_type=0 retract) first
        ok1261, _ = _send_wb_order(
            1261,
            data={"operate_type": 1, "move_type": 0},
            use_project=False,
            str_order_id=False,
        )
        if ok1261:
            return True, "Recuando filamento na extrusora..."
        ftype = 2
        idx = -1
        label = "Recuando filamento da extrusora..."
    else:
        ftype = 3
        idx = -1
        label = "Finalizando operação de filamento..."
    ok, msg = _send_box_order(1208, {"feed_status": {"slot_index": idx, "type": ftype}}, box_index=box_index)
    return (True, label) if ok else (False, msg)


# ============================================================================
# Workbench Extensions: Printer Local / USB (U-Disk) / Cloud File Manager
# ============================================================================
_wb_files_lock = threading.Lock()
def _wb_thumbs_file():
    return os.path.join(_get_data_dir(), "wb_thumbs.json")


_wb_thumbs_path = os.path.join(PLUGIN_DIR, "wb_thumbs.json")
_wb_thumb_index = {}       # normalized file key -> thumbnail url or data URI
_wb_thumb_index_ts = 0.0
_wb_thumb_disk_loaded = False
_wb_files_state = {
    "printer_id": None,
    "local": [],
    "local_ts": 0.0,
    "local_loading": False,
    "local_error": "",
    "udisk": [],
    "udisk_ts": 0.0,
    "udisk_loading": False,
    "udisk_error": "",
    "cloud": [],
    "cloud_ts": 0.0,
    "cloud_loading": False,
    "cloud_error": "",
    "cloud_store": None,
}


def _wb_thumb_keys(name):
    s = str(name or "").strip().lower()
    if not s:
        return []
    s = os.path.basename(s.replace("\\", "/"))
    for ext in (".gcode.3mf", ".gcode", ".gco", ".3mf"):
        if s.endswith(ext):
            s = s[:-len(ext)].strip()
            break
    keys = [s] if s else []
    no_dup = re.sub(r"\(\d+\)$", "", s).strip()
    if no_dup and no_dup not in keys:
        keys.append(no_dup)
    return keys


def _wb_load_thumb_disk_locked():
    global _wb_thumb_disk_loaded
    if _wb_thumb_disk_loaded:
        return
    _wb_thumb_disk_loaded = True
    try:
        tpath = _wb_thumbs_file()
        if os.path.exists(tpath):
            with open(tpath, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(k, str) and isinstance(v, str) and v:
                        _wb_thumb_index[k] = v
    except Exception:
        pass


def _wb_remember_thumb(name, thumb, persist=False):
    t = str(thumb or "").strip()
    if not t or not (t.startswith("http://") or t.startswith("https://") or t.startswith("data:image/")):
        return
    keys = _wb_thumb_keys(name)
    if not keys:
        return
    with _wb_files_lock:
        _wb_load_thumb_disk_locked()
        for k in keys:
            _wb_thumb_index[k] = t
        if persist:
            try:
                tpath = _wb_thumbs_file()
                disk = {}
                if os.path.exists(tpath):
                    with open(tpath, "r", encoding="utf-8") as fh:
                        loaded = json.load(fh)
                        if isinstance(loaded, dict):
                            disk = loaded
                disk[keys[0]] = t
                # Keep the cache compact (most recent 60 local uploads)
                if len(disk) > 60:
                    for old_k in list(disk.keys())[:-60]:
                        disk.pop(old_k, None)
                tmp = tpath + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(disk, fh, ensure_ascii=False)
                os.replace(tmp, tpath)
            except Exception:
                pass


def _wb_lookup_thumb(name):
    keys = _wb_thumb_keys(name)
    if not keys:
        return ""
    with _wb_files_lock:
        _wb_load_thumb_disk_locked()
        for k in keys:
            val = _wb_thumb_index.get(k)
            if val:
                return val
    return ""


def _wb_refresh_thumb_index(token, force=False):
    global _wb_thumb_index_ts
    if not token:
        return
    with _wb_files_lock:
        _wb_load_thumb_disk_locked()
        if not force and _wb_thumb_index_ts and (_now() - _wb_thumb_index_ts) < 60.0:
            return
        _wb_thumb_index_ts = _now()
    # 1. Recent cloud projects (almost every file on the printer came through here with 3D `img`)
    try:
        r_proj = _http_json("GET", "%s?page=1&limit=100" % PROJECTS_PATH, token=token, timeout=15)
        for p in ((r_proj.get("data") or []) if isinstance(r_proj, dict) else []):
            if not isinstance(p, dict):
                continue
            img = str(p.get("img") or p.get("thumbnail") or "").strip()
            if not img:
                continue
            for cand in (p.get("gcode_name"), p.get("filename"), p.get("name")):
                if cand:
                    _wb_remember_thumb(cand, img, persist=False)
    except Exception:
        pass
    # 2. Cloud saved files
    try:
        r_files = _http_json("POST", USER_FILES_PATH, {"page": 1, "limit": 100}, token=token, timeout=15)
        for it in ((r_files.get("data") or []) if isinstance(r_files, dict) else []):
            if not isinstance(it, dict):
                continue
            thumb = str(it.get("thumbnail") or it.get("img") or "").strip()
            if not thumb:
                continue
            for cand in (it.get("old_filename"), it.get("filename")):
                if cand:
                    _wb_remember_thumb(cand, thumb, persist=False)
    except Exception:
        pass


def _wb_reset_printer_files_if_switched(printer_id):
    if printer_id is None:
        return
    with _wb_files_lock:
        if _wb_files_state["printer_id"] is not None and str(_wb_files_state["printer_id"]) != str(printer_id):
            _wb_files_state["local"] = []
            _wb_files_state["local_ts"] = 0.0
            _wb_files_state["local_loading"] = False
            _wb_files_state["local_error"] = ""
            _wb_files_state["udisk"] = []
            _wb_files_state["udisk_ts"] = 0.0
            _wb_files_state["udisk_loading"] = False
            _wb_files_state["udisk_error"] = ""
        _wb_files_state["printer_id"] = printer_id


def _wb_normalize_printer_file_records(records):
    items = []
    if not isinstance(records, list):
        return items
    for rec in records:
        if not isinstance(rec, dict):
            continue
        name = str(rec.get("filename") or rec.get("name") or "").strip()
        if not name:
            continue
        is_dir = bool(rec.get("is_dir"))
        if is_dir:
            continue
        ts_val = rec.get("timestamp")
        try:
            ts_int = int(ts_val) if ts_val is not None else 0
        except Exception:
            ts_int = 0
        size_val = rec.get("size")
        try:
            size_int = int(size_val) if size_val is not None else 0
        except Exception:
            size_int = 0
        items.append({
            "name": name,
            "size": size_int,
            "timestamp": ts_int,
            "path": str(rec.get("path") or rec.get("filepath") or ""),
            "thumbnail": str(rec.get("thumbnail") or rec.get("img") or rec.get("pic") or "").strip(),
        })
    items.sort(key=lambda x: (x.get("timestamp", 0), x.get("name", "")), reverse=True)
    return items


def _wb_handle_mqtt_file_event(printer_id, payload):
    if not isinstance(payload, dict):
        return
    action = str(payload.get("action") or "").strip()
    state = str(payload.get("state") or "").strip().lower()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    records = data.get("records")
    if records is None and isinstance(data.get("files"), list):
        records = data.get("files")
    with _wb_files_lock:
        if printer_id is not None:
            _wb_files_state["printer_id"] = printer_id
        if action == "listLocal":
            if state == "done":
                _wb_files_state["local"] = _wb_normalize_printer_file_records(records or [])
                _wb_files_state["local_ts"] = _now()
                _wb_files_state["local_loading"] = False
                _wb_files_state["local_error"] = ""
            elif state in ("fail", "failed", "error"):
                _wb_files_state["local_loading"] = False
                _wb_files_state["local_error"] = "A impressora não conseguiu listar os arquivos internos."
        elif action == "listUdisk":
            if state == "done":
                _wb_files_state["udisk"] = _wb_normalize_printer_file_records(records or [])
                _wb_files_state["udisk_ts"] = _now()
                _wb_files_state["udisk_loading"] = False
                _wb_files_state["udisk_error"] = ""
            elif state in ("fail", "failed", "error"):
                _wb_files_state["udisk"] = []
                _wb_files_state["udisk_loading"] = False
                _wb_files_state["udisk_error"] = "Nenhum pendrive USB detectado ou erro ao ler o U-Disk."
        elif action == "deleteLocal" and state in ("success", "done"):
            fn = str(data.get("filename") or "").strip()
            if fn:
                _wb_files_state["local"] = [x for x in _wb_files_state["local"] if x.get("name") != fn]
        elif action == "deleteUdisk" and state in ("success", "done"):
            fn = str(data.get("filename") or "").strip()
            if fn:
                _wb_files_state["udisk"] = [x for x in _wb_files_state["udisk"] if x.get("name") != fn]


def _get_wb_files_snapshot(printer_id=None):
    _wb_reset_printer_files_if_switched(printer_id)
    with _wb_files_lock:
        _wb_load_thumb_disk_locked()
        def _attach_thumbs(lst):
            out = []
            for it in lst:
                copy_it = dict(it)
                if not copy_it.get("thumbnail"):
                    for k in _wb_thumb_keys(copy_it.get("name")):
                        tv = _wb_thumb_index.get(k)
                        if tv:
                            copy_it["thumbnail"] = tv
                            break
                out.append(copy_it)
            return out
        return {
            "local": _attach_thumbs(_wb_files_state["local"]),
            "local_ts": _wb_files_state["local_ts"],
            "local_loading": _wb_files_state["local_loading"],
            "local_error": _wb_files_state["local_error"],
            "udisk": _attach_thumbs(_wb_files_state["udisk"]),
            "udisk_ts": _wb_files_state["udisk_ts"],
            "udisk_loading": _wb_files_state["udisk_loading"],
            "udisk_error": _wb_files_state["udisk_error"],
            "cloud": _attach_thumbs(_wb_files_state["cloud"]),
            "cloud_ts": _wb_files_state["cloud_ts"],
            "cloud_loading": _wb_files_state["cloud_loading"],
            "cloud_error": _wb_files_state["cloud_error"],
            "cloud_store": dict(_wb_files_state["cloud_store"]) if isinstance(_wb_files_state["cloud_store"], dict) else None,
        }


def wb_list_files(source="local"):
    """Fetch printer local (order 103), USB/U-Disk (order 101), or Cloud files (/work/index/files)."""
    src = str(source or "local").strip().lower()
    if src not in ("local", "udisk", "cloud"):
        return False, "Origem de arquivos inválida."
    with STATE.lock:
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
        printer = dict(STATE.printer or {})
        mqtt_ok = STATE.mqtt_connected
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud primeiro."
    pid = printer.get("id")
    _wb_reset_printer_files_if_switched(pid)

    if src == "cloud":
        with _wb_files_lock:
            _wb_files_state["cloud_loading"] = True
            _wb_files_state["cloud_error"] = ""
        try:
            body = {"page": 1, "limit": 50}
            mtype = printer.get("machine_type")
            if mtype is not None:
                try:
                    body["machine_type"] = int(mtype)
                except Exception:
                    pass
            resp = _http_json("POST", USER_FILES_PATH, body, token=token, timeout=20)
            if resp.get("code") != 1:
                raise RuntimeError(resp.get("msg") or ("code=%s" % resp.get("code")))
            raw_list = resp.get("data") or []
            cloud_items = []
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                fid = item.get("id")
                if fid is None:
                    continue
                name = str(item.get("old_filename") or item.get("filename") or ("Arquivo #%s" % fid)).strip()
                size_int = _as_int(item.get("size")) or 0
                ts_int = _as_int(item.get("update_time") or item.get("time")) or 0
                est_sec = _as_int(item.get("estimate"))
                cloud_items.append({
                    "id": int(fid),
                    "gcode_id": _as_int(item.get("gcode_id")),
                    "name": name,
                    "size": size_int,
                    "timestamp": ts_int,
                    "thumbnail": str(item.get("thumbnail") or "").strip(),
                    "estimate": est_sec,
                    "material": str(item.get("material_name") or "").strip(),
                    "usage": item.get("supplies_usage"),
                })
            store_info = None
            try:
                sresp = _http_json("POST", USER_STORE_PATH, {}, token=token, timeout=12)
                sdata = sresp.get("data") if isinstance(sresp, dict) else None
                if isinstance(sdata, dict):
                    store_info = {
                        "used_bytes": _as_int(sdata.get("used_bytes") or sdata.get("used") or sdata.get("user_used_space")) or 0,
                        "total_bytes": _as_int(sdata.get("total_bytes") or sdata.get("total") or sdata.get("user_total_space")) or (2 * 1024 * 1024 * 1024),
                    }
            except Exception:
                pass
            with _wb_files_lock:
                _wb_files_state["cloud"] = cloud_items
                _wb_files_state["cloud_ts"] = _now()
                _wb_files_state["cloud_loading"] = False
                _wb_files_state["cloud_error"] = ""
                if store_info is not None:
                    _wb_files_state["cloud_store"] = store_info
            return True, "%d arquivo(s) na Nuvem Anycubic." % len(cloud_items)
        except Exception as exc:
            with _wb_files_lock:
                _wb_files_state["cloud_loading"] = False
                _wb_files_state["cloud_error"] = str(exc)
            return False, "Erro ao listar arquivos da nuvem: %s" % exc

    if not pid:
        return False, "Selecione uma impressora primeiro."
    if printer.get("device_status") != 1:
        err = "A impressora está offline na Anycubic Cloud."
        with _wb_files_lock:
            _wb_files_state[src + "_loading"] = False
            _wb_files_state[src + "_error"] = err
        return False, err

    if not mqtt_ok:
        try:
            start_monitoring_for_selection()
        except Exception:
            pass

    order_id = 103 if src == "local" else 101
    req_ts = _now()
    with _wb_files_lock:
        _wb_files_state[src + "_loading"] = True
        _wb_files_state[src + "_error"] = ""
    ok, msg = _send_wb_order(order_id, use_project=False, str_order_id=False)
    if not ok:
        with _wb_files_lock:
            _wb_files_state[src + "_loading"] = False
            _wb_files_state[src + "_error"] = msg
        return False, msg

    # Populate 3D thumbnail index from cloud projects & cloud files while printer replies over MQTT
    try:
        _wb_refresh_thumb_index(token, force=False)
    except Exception:
        pass

    # Wait briefly for MQTT response so the UI updates right away
    deadline = _now() + 5.0
    while _now() < deadline:
        with _wb_files_lock:
            if not _wb_files_state[src + "_loading"] or _wb_files_state[src + "_ts"] >= req_ts:
                count = len(_wb_files_state[src])
                err = _wb_files_state[src + "_error"]
                if err:
                    return False, err
                label = "impressora" if src == "local" else "pendrive USB"
                return True, "%d arquivo(s) encontrado(s) (%s)." % (count, label)
        time.sleep(0.25)

    with _wb_files_lock:
        _wb_files_state[src + "_loading"] = False
        if not _wb_files_state[src] and not _wb_files_state[src + "_error"]:
            _wb_files_state[src + "_error"] = (
                "Sem resposta da impressora via MQTT. Verifique se ela está online e tente Atualizar."
                if src == "local" else
                "Nenhum pendrive USB respondeu (verifique se há um USB conectado na impressora)."
            )
    return True, "Solicitação enviada para a impressora."


def wb_print_saved_file(source, filename="", file_id=None, filepath="", options=None):
    """Start printing a file already stored on the printer (local/USB) or in Anycubic Cloud."""
    src = str(source or "local").strip().lower()
    fname = str(filename or "").strip()
    opts = dict(options or {}) if isinstance(options, dict) else {}
    prefs = _get_wb_print_prefs()

    task_settings = {
        "auto_leveling": 1 if opts.get("auto_leveling", prefs.get("auto_leveling", True)) else 0,
        "vibration_compensation": 1 if opts.get("vibration_compensation", prefs.get("vibration_compensation", False)) else 0,
        "camera_timelapse": 1 if opts.get("camera_timelapse", prefs.get("camera_timelapse", False)) else 0,
        "flow_calibration": 1 if opts.get("flow_calibration", prefs.get("flow_calibration", False)) else 0,
        "ai_detection": 0,
    }

    if src == "cloud":
        if file_id is None:
            return False, "ID do arquivo na nuvem não informado."
        start_opts = {
            "auto_leveling": bool(task_settings["auto_leveling"]),
            "vibration_compensation": bool(task_settings["vibration_compensation"]),
            "camera_timelapse": bool(task_settings["camera_timelapse"]),
            "flow_calibration": bool(task_settings["flow_calibration"]),
            "is_delete_file": 0,
            "file_name": fname,
        }
        return start_print(int(file_id), options=start_opts)

    if src not in ("local", "udisk"):
        return False, "Origem de arquivo inválida."
    if not fname:
        return False, "Nome do arquivo não informado."

    with STATE.lock:
        printer = dict(STATE.printer or {})
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud antes de iniciar uma impressão."
    pid = printer.get("id")
    if not pid:
        return False, "Selecione uma impressora primeiro."
    try:
        fresh = select_printer_by_id(pid)
    except Exception as exc:
        return False, "Não foi possível verificar a impressora: %s" % exc
    if fresh is None:
        return False, "Impressora não encontrada nesta conta."
    printer = fresh
    if printer.get("device_status") != 1:
        return False, "A impressora está offline na Anycubic Cloud."

    fresh_projects = None
    try:
        fresh_projects = get_projects()
        active = find_active_project(fresh_projects, printer.get("id"))
        with STATE.lock:
            if str((STATE.printer or {}).get("id")) == str(printer.get("id")):
                STATE.project = dict(active) if active else None
                STATE.project_ts = _now()
                STATE.project_error = ""
    except Exception:
        fresh_projects = None

    if _print_in_progress(printer, projects=fresh_projects):
        return False, "Já existe uma impressão em andamento em %s." % (printer.get("name") or "esta impressora")

    clean_path = "/" + str(filepath or "").lstrip("/")
    filetype = 1 if src == "local" else 2
    body = {
        "order_id": 1,
        "printer_id": int(printer.get("id")),
        "project_id": 0,
        "order_type": 1,
        "data": {
            "filetype": filetype,
            "file_key": "",
            "file_name": fname,
            "filename": fname,
            "filepath": clean_path,
            "task_settings": task_settings,
        },
        "settings": None,
    }
    try:
        resp = _http_json("POST", SEND_ORDER_PATH, body, token=token, timeout=30)
    except Exception as exc:
        return False, "Falha ao enviar comando de impressão: %s" % exc

    if resp.get("code") == 1:
        global _wb_last_started_name, _wb_last_started_slots
        _set_print_started_ts(printer.get("id"))
        _wb_last_started_name = fname
        _wb_last_started_slots = None
        return True, "Impressão iniciada em %s: %s" % (printer.get("name") or "impressora", fname)
    return False, "A Anycubic Cloud recusou a impressão: %s" % (resp.get("msg") or resp)


def wb_delete_saved_file(source, filename="", file_id=None, filepath=""):
    """Delete a file from printer local memory (order 104), USB (order 102), or Cloud (/work/index/delFiles)."""
    src = str(source or "local").strip().lower()
    fname = str(filename or "").strip()
    with STATE.lock:
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud primeiro."

    if src == "cloud":
        if file_id is None:
            return False, "ID do arquivo na nuvem não informado."
        try:
            resp = _http_json("POST", DELETE_CLOUD_FILES_PATH, {"idArr": [int(file_id)]}, token=token, timeout=20)
            if resp.get("code") != 1:
                return False, "Erro ao excluir da nuvem: %s" % (resp.get("msg") or resp)
            with _wb_files_lock:
                _wb_files_state["cloud"] = [x for x in _wb_files_state["cloud"] if x.get("id") != int(file_id)]
            return True, "Arquivo removido da Nuvem Anycubic: %s" % (fname or ("#%s" % file_id))
        except Exception as exc:
            return False, "Falha ao excluir da nuvem: %s" % exc

    if src not in ("local", "udisk"):
        return False, "Origem de arquivo inválida."
    if not fname:
        return False, "Nome do arquivo não informado."

    order_id = 104 if src == "local" else 102
    clean_path = "/" + str(filepath or "").lstrip("/")
    ok, msg = _send_wb_order(
        order_id,
        data={"filename": fname, "filetype": -1, "path": clean_path},
        use_project=False,
        str_order_id=False,
    )
    if not ok:
        return False, msg
    with _wb_files_lock:
        _wb_files_state[src] = [x for x in _wb_files_state[src] if x.get("name") != fname]
    return True, "Arquivo excluído: %s" % fname


_wb_skip_lock = threading.RLock()
_wb_skip_geom_cache = {}
_wb_skip_state = {
    "printer_id": None,
    "taskid": None,
    "gcode_id": None,
    "objects": [],
    "skipped": [],
    "exclude_object": False,
    "plate_img": "",
    "geometry": {},
    "loading": False,
    "error": "",
    "ts": 0.0,
    "mqtt_ts": 0.0,
}


def _cache_gcode_object_geometry(source, name):
    """Parse EXCLUDE_OBJECT_DEFINE polygons/centers from a G-code file or bytes for 2D plate hover."""
    try:
        head = b""
        if isinstance(source, (bytes, bytearray)):
            head = bytes(source[:524288])
        elif isinstance(source, str) and os.path.isfile(source):
            with open(source, "rb") as fh:
                head = fh.read(524288)
        if not head:
            return
        text = head.decode("utf-8", "ignore")
        objs = {}
        bed_w, bed_h = 250.0, 250.0
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("; printable_area") or s.startswith("; bed_shape"):
                pts = re.findall(r"(-?\d+(?:\.\d+)?)\s*x\s*(-?\d+(?:\.\d+)?)", s)
                if pts:
                    xs = [float(p[0]) for p in pts]
                    ys = [float(p[1]) for p in pts]
                    if max(xs) > 50 and max(ys) > 50:
                        bed_w, bed_h = max(xs), max(ys)
            elif "EXCLUDE_OBJECT_DEFINE" in s:
                m_name = re.search(r"NAME=([^\s]+)", s)
                if not m_name:
                    continue
                oname = m_name.group(1).strip()
                center = None
                m_ctr = re.search(r"CENTER=([-\d\.]+),([-\d\.]+)", s)
                if m_ctr:
                    center = [float(m_ctr.group(1)), float(m_ctr.group(2))]
                poly = []
                m_poly = re.search(r"POLYGON=(\[\[.*?\]\])", s)
                if m_poly:
                    try:
                        raw_p = json.loads(m_poly.group(1))
                        if isinstance(raw_p, list):
                            poly = [[float(pt[0]), float(pt[1])] for pt in raw_p if isinstance(pt, list) and len(pt) >= 2]
                    except Exception:
                        poly = []
                objs[oname] = {"center": center, "polygon": poly}
        if objs:
            key = os.path.basename(str(name or "")).lower()
            stem = re.sub(r"(\.gcode)?(\.3mf)?$", "", key)
            with _wb_skip_lock:
                if len(_wb_skip_geom_cache) > 20:
                    _wb_skip_geom_cache.clear()
                entry = {"bed": [bed_w, bed_h], "objects": objs}
                _wb_skip_geom_cache[key] = entry
                if stem:
                    _wb_skip_geom_cache[stem] = entry
    except Exception:
        pass


def _lookup_skip_geometry(filename):
    if not filename:
        return {}
    key = os.path.basename(str(filename)).lower()
    stem = re.sub(r"(\.gcode)?(\.3mf)?$", "", key)
    with _wb_skip_lock:
        return dict(_wb_skip_geom_cache.get(key) or _wb_skip_geom_cache.get(stem) or {})


def _wb_handle_mqtt_print_start_objects(printer_id, payload):
    """Capture source_info.models from buried/report PrintStart as fallback object list."""
    if not isinstance(payload, dict):
        return
    data = payload.get("data")
    if not isinstance(data, dict):
        return
    src_info = data.get("source_info")
    if isinstance(src_info, str):
        try:
            src_info = json.loads(src_info)
        except Exception:
            src_info = None
    if not isinstance(src_info, dict):
        return
    models = src_info.get("models")
    if not isinstance(models, list) or not models:
        return
    names = []
    seen = set()
    for m in models:
        if isinstance(m, dict):
            n = str(m.get("name") or "").strip()
            if n and n not in seen:
                seen.add(n)
                names.append(n)
    if not names:
        return
    tid = str(data.get("taskid") or "")
    with _wb_skip_lock:
        if _wb_skip_state.get("printer_id") in (None, printer_id) and not _wb_skip_state.get("objects"):
            _wb_skip_state["printer_id"] = printer_id
            if tid:
                _wb_skip_state["taskid"] = tid
            _wb_skip_state["objects"] = names
            _wb_skip_state["exclude_object"] = True


def _wb_handle_mqtt_skip_event(printer_id, payload):
    """Store live objects_skip_parts reported by the printer on skip/report."""
    if not isinstance(payload, dict):
        return
    data = payload.get("data")
    if not isinstance(data, dict):
        return
    parts = data.get("objects_skip_parts")
    if not isinstance(parts, list):
        return
    clean = []
    seen = set()
    for item in parts:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            clean.append(s)
    with _wb_skip_lock:
        if _wb_skip_state.get("printer_id") in (None, printer_id):
            _wb_skip_state["printer_id"] = printer_id
            _wb_skip_state["skipped"] = clean
            _wb_skip_state["mqtt_ts"] = _now()


def _wb_get_skip_snapshot(printer_id, task_id=None):
    """Return a JSON-safe snapshot of the current print's skippable objects."""
    with _wb_skip_lock:
        if _wb_skip_state.get("printer_id") != printer_id or (
            task_id is not None and _wb_skip_state.get("taskid") not in (None, str(task_id))
        ):
            return {
                "objects": [],
                "skipped": [],
                "exclude_object": False,
                "plate_img": "",
                "geometry": {},
                "loading": False,
                "error": "",
            }
        return {
            "objects": list(_wb_skip_state.get("objects") or []),
            "skipped": list(_wb_skip_state.get("skipped") or []),
            "exclude_object": bool(_wb_skip_state.get("exclude_object")),
            "plate_img": str(_wb_skip_state.get("plate_img") or ""),
            "geometry": dict(_wb_skip_state.get("geometry") or {}),
            "loading": bool(_wb_skip_state.get("loading")),
            "error": str(_wb_skip_state.get("error") or ""),
        }


def _extract_plate_objects(gcode_info_data):
    """Extract (object_names, exclude_object_flag) from /work/gcode/info response data."""
    if not isinstance(gcode_info_data, dict):
        return [], False
    plate_info = gcode_info_data.get("plate_info")
    if isinstance(plate_info, str):
        try:
            plate_info = json.loads(plate_info)
        except Exception:
            plate_info = []
    if not isinstance(plate_info, list):
        plate_info = [plate_info] if isinstance(plate_info, dict) else []
    names = []
    seen = set()
    exclude_flag = False
    for entry in plate_info:
        if not isinstance(entry, dict):
            continue
        part = entry.get("part")
        if not isinstance(part, dict):
            continue
        if _as_int(part.get("exclude_object")) == 1 or part.get("exclude_object") is True:
            exclude_flag = True
        obj_list = part.get("object_name") or []
        if isinstance(obj_list, list):
            for n in obj_list:
                s = str(n or "").strip()
                if s and s not in seen:
                    seen.add(s)
                    names.append(s)
    return names, exclude_flag


_skip_query_in_flight = False


def wb_query_skip_objects():
    """Fetch skippable object list from /work/gcode/info and query live skipped parts via MQTT."""
    global _skip_query_in_flight
    with _wb_skip_lock:
        if _skip_query_in_flight:
            return True, "Consulta já em andamento."
        _skip_query_in_flight = True
    try:
        return _wb_query_skip_objects_impl()
    finally:
        with _wb_skip_lock:
            _skip_query_in_flight = False


def _wb_query_skip_objects_impl():
    with STATE.lock:
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
        printer = dict(STATE.printer or {})
        project = dict(STATE.project or {}) if STATE.project else None
        mqtt_svc = STATE.mqtt_service if STATE.mqtt_connected else None
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud primeiro."
    pid = printer.get("id")
    if not pid:
        return False, "Selecione uma impressora primeiro."

    if not project or (not project.get("gcode_id") and not project.get("file_id") and not project.get("gcode_name")):
        try:
            projects = get_projects(limit=5)
            active = find_active_project(projects, pid)
            if active:
                project = active
                with STATE.lock:
                    STATE.project = dict(active)
                    STATE.project_ts = _now()
        except Exception:
            pass

    if not project:
        return False, "Nenhuma impressão ativa encontrada."

    task_id = str(project.get("id") or project.get("taskid") or "")
    gcode_id = project.get("gcode_id") or project.get("file_id") or None
    if not gcode_id:
        gname = str(project.get("gcode_name") or "").strip().lower()
        if gname:
            with _wb_files_lock:
                for cf in (_wb_files_state.get("cloud") or []):
                    cname = str(cf.get("name") or "").strip().lower()
                    if cname == gname or cname.startswith(gname):
                        gcode_id = cf.get("id")
                        break

    geom = _lookup_skip_geometry(project.get("gcode_name") or "")
    with _wb_skip_lock:
        same_job = (
            _wb_skip_state.get("printer_id") == pid
            and _wb_skip_state.get("taskid") == task_id
            and (not gcode_id or _wb_skip_state.get("gcode_id") == gcode_id)
        )
        if not same_job:
            _wb_skip_state.update({
                "printer_id": pid,
                "taskid": task_id,
                "gcode_id": gcode_id,
                "objects": [],
                "skipped": [],
                "exclude_object": False,
                "plate_img": "",
                "geometry": geom,
                "loading": True,
                "error": "",
                "ts": 0.0,
                "mqtt_ts": 0.0,
            })
        else:
            _wb_skip_state["loading"] = True
            _wb_skip_state["error"] = ""
            if gcode_id and not _wb_skip_state.get("gcode_id"):
                _wb_skip_state["gcode_id"] = gcode_id
            if not _wb_skip_state.get("geometry") and geom:
                _wb_skip_state["geometry"] = geom
        cached_objs = list(_wb_skip_state.get("objects") or [])

    if gcode_id and not cached_objs:
        try:
            resp = _http_json("GET", "%s?id=%s" % (GCODE_INFO_PATH, gcode_id), None, token=token, timeout=5)
            if resp.get("code") == 1 and isinstance(resp.get("data"), dict):
                names, excl = _extract_plate_objects(resp["data"])
                pimg = str(resp["data"].get("img") or resp["data"].get("image_id") or "")
                with _wb_skip_lock:
                    if names:
                        _wb_skip_state["objects"] = names
                    _wb_skip_state["exclude_object"] = excl or bool(names)
                    if pimg.startswith("http"):
                        _wb_skip_state["plate_img"] = pimg
                    _wb_skip_state["ts"] = _now()
            else:
                with _wb_skip_lock:
                    _wb_skip_state["error"] = resp.get("msg") or "Falha ao ler peças do G-code."
        except Exception as exc:
            with _wb_skip_lock:
                _wb_skip_state["error"] = "Erro ao consultar peças: %s" % exc

    if mqtt_svc is not None:
        try:
            mqtt_svc.publish_skip_query()
        except Exception:
            pass

    with _wb_skip_lock:
        _wb_skip_state["loading"] = False
    return True, "Lista de peças atualizada."


def wb_skip_objects(parts):
    """Send Anycubic Cloud order_id=1238 to skip one or more objects on the active plate."""
    clean_parts = []
    seen = set()
    if isinstance(parts, str):
        parts = [parts]
    if isinstance(parts, list):
        for p in parts:
            s = str(p or "").strip()
            if s and s not in seen:
                seen.add(s)
                clean_parts.append(s)
    if not clean_parts:
        return False, "Selecione pelo menos uma peça para pular."

    with STATE.lock:
        token = STATE.workbench_token
        logged_in = STATE.is_logged_in()
        printer = dict(STATE.printer or {})
        mqtt_svc = STATE.mqtt_service if STATE.mqtt_connected else None
    if not logged_in or not token:
        return False, "Faça login na Anycubic Cloud primeiro."
    pid = printer.get("id")
    if not pid:
        return False, "Selecione uma impressora primeiro."
    device_status = _as_int(printer.get("device_status"))
    if device_status is not None and device_status != 1:
        return False, "A impressora está offline na nuvem."

    body = {
        "order_id": SKIP_OBJECTS_ORDER_ID,
        "printer_id": int(pid),
        "data": {"objects_skip_parts": clean_parts},
    }
    try:
        resp = _http_json("POST", SEND_ORDER_PATH, body, token=token, timeout=20)
    except Exception as exc:
        return False, "Falha ao enviar comando para pular peças: %s" % exc
    if resp.get("code") != 1:
        return False, "Anycubic Cloud recusou o comando: %s" % (resp.get("msg") or resp)

    with _wb_skip_lock:
        cur = list(_wb_skip_state.get("skipped") or [])
        for s in clean_parts:
            if s not in cur:
                cur.append(s)
        _wb_skip_state["skipped"] = cur

    if mqtt_svc is not None:
        try:
            time.sleep(0.35)
            mqtt_svc.publish_skip_query()
        except Exception:
            pass

    return True, "Peça(s) pulada(s): %d" % len(clean_parts)


def _sync_plate_from_printer(printer, status_payload):
    """Sync build plate from printer's reported hotbed_settings.material (1=Textured, 2=Smooth, 3=Cool)."""
    sources = []
    if isinstance(status_payload, dict):
        sources.append(status_payload)
    if isinstance(printer, dict):
        param = printer.get("parameter")
        if isinstance(param, dict):
            sources.append(param)
    hb = _find(sources, ["hotbed_settings"]) if sources else None
    mat = None
    if isinstance(hb, dict):
        mat = _as_int(hb.get("material"))
    if mat is None and sources:
        mat = _as_int(_find(sources, ["hotbed_material", "bed_material"]))
    rev_map = {1: "Textured PEI Plate", 2: "Smooth PEI Plate", 3: "Cool Plate"}
    detected = rev_map.get(mat)
    if detected:
        pid = str((printer or {}).get("id") or _current_printer_id()).strip()
        cur_prefs = _get_wb_print_prefs()
        if cur_prefs.get("plate_type") != detected:
            with _wb_prefs_lock:
                _set_wb_hw_pref_locked(pid, {
                    "plate_type": detected,
                    "last_calibrated_plate": detected,
                })
                _save_wb_print_prefs_locked()


def build_status():
    with STATE.lock:
        printer = dict(STATE.printer or {})
        status_payload = STATE.status_payload
        print_payload = STATE.print_payload
        logged_in = STATE.is_logged_in()
        email = STATE.email
        monitoring = STATE.monitoring
        connected = STATE.mqtt_connected
        mqtt_error = STATE.mqtt_error
        last_message = STATE.last_message_ts
        project = dict(STATE.project) if isinstance(STATE.project, dict) else None
        project_ts = STATE.project_ts
        project_error = STATE.project_error
        camera_state = STATE.camera_state
        camera_error = STATE.camera_error
        camera_started = STATE.camera_started
        video_ts = STATE.video_ts
        live_stage = dict(_wb_stage_current) if isinstance(_wb_stage_current, dict) else None
        stage_history = [dict(item) for item in _wb_stage_history]

    payloads = [status_payload, print_payload]
    # print/report is the printer's live job stream. status/report is a slower
    # heartbeat and can still carry the cloud's older project snapshot, which
    # on some firmware contains curr_layer=0, total_layers=-1 and remain_time=-1.
    # Search print/report first for job counters so those sentinels cannot mask
    # the live values; state and temperatures still read from both payloads.
    job_payloads = [print_payload, status_payload]
    # Fall back to the temps the cloud recorded in the printer list, so the
    # dashboard is not empty before the first status/report arrives.
    parameter = printer.get("parameter")
    param_dict = parameter if isinstance(parameter, dict) else None
    temp_payloads = []
    if _wb_mqtt_temp is not None:
        temp_payloads.append(_wb_mqtt_temp)
    if param_dict is not None:
        temp_payloads.append(param_dict)
    temp_payloads.extend(payloads)
    notice, notice_error, _ = STATE.take_notice()
    watch = watch_snapshot()

    # Whether a job is running is decided in _print_in_progress(): the live MQTT
    # report when it is fresh, otherwise cloud project evidence that shows work
    # that has started and not finished. A stale cached printer snapshot that
    # still says "busy" must not put a job on the dashboard.
    _sync_plate_from_printer(printer, status_payload)
    printing = _print_in_progress(printer)
    if printing:
        job_active = True
        job_paused = _project_paused(project)
        job_status = _project_status(project)
        job_settings = _project_settings(project)
    else:
        job_active = False
        job_paused = False
        job_status = None
        job_settings = {}
    with STATE.lock:
        upload = dict(STATE.upload) if isinstance(STATE.upload, dict) else None
        if upload and upload.get("done") and upload.get("ok") is not False:
            done_ts = float(upload.get("done_ts") or 0.0)
            if done_ts and (_now() - done_ts) >= 3.5:
                STATE.upload = None
                upload = None

    def one(keys, from_=None):
        return _find(from_ if from_ is not None else payloads, keys)

    def job_one(keys):
        # Payload order wins over key order here: a live print/report field
        # must not lose to a differently named stale field in status/report.
        for payload in job_payloads:
            if payload is None:
                continue
            value = _find([payload], keys)
            if value is not None:
                return value
        return None

    nozzle = _as_float(one(["curr_nozzle_temp", "nozzle_temp", "nozzle_temperature"], temp_payloads))
    nozzle_target = _as_float(one(["target_nozzle_temp", "nozzle_target_temp", "target_nozzle"], temp_payloads))
    bed = _as_float(one(["curr_hotbed_temp", "bed_temp", "hotbed_temp"], temp_payloads))
    bed_target = _as_float(one(["target_hotbed_temp", "bed_target_temp", "target_hotbed"], temp_payloads))

    progress = _progress_percent(job_payloads)
    layer = _metric_int(
        job_one(["curr_layer", "current_layer", "layer", "layer_num"]))
    total_layers = _metric_int(
        job_one(["total_layers", "total_layer", "layer_count", "layers_total"]),
        minimum=1)
    print_state = _find_first_payload([print_payload, job_settings, status_payload], ["print_status", "state", "status"])
    if print_state is None:
        print_state = one(["print_status", "state", "status", "device_status"])
    filename = job_one(["filename", "file_name", "gcode_name", "task_name", "model"])
    remaining = _metric_float(
        job_one(["remain_time", "remaining_time", "print_remain_time", "left_time"]))
    elapsed = _metric_float(
        job_one(["print_time", "elapsed_time", "printing_time"]))

    job_file = (project.get("gcode_name") or project.get("name")
                or project.get("file_name") or "") if project else ""
    job_progress = _metric_float(project.get("progress")) if project else None
    job_remaining = _metric_float(project.get("remain_time")) if project else None
    if job_remaining is None:
        job_remaining = _metric_float(job_settings.get("remain_time"))
    job_layer = _metric_int(job_settings.get("curr_layer"))
    job_total = _metric_int(job_settings.get("total_layers"), minimum=1)
    job_elapsed = _metric_float(job_settings.get("print_time"))

    # Never let a 5-min stale status_payload drag progress below fresh print_payload or HTTP project
    live_print_pct = _progress_percent([print_payload])
    if live_print_pct is not None:
        progress = live_print_pct
    elif job_progress is not None:
        progress = round(job_progress, 1)
    if progress is not None and job_progress is not None and printing:
        if job_progress > progress and live_print_pct is None:
            progress = round(job_progress, 1)
    if not filename and job_file:
        filename = job_file
    if printing and not filename and _wb_last_started_name:
        filename = _wb_last_started_name
    # Resolve detailed continuous stage (live MQTT > HTTP project status_params/print_status > fallback)
    resolved_stage = None
    if printing:
        if job_paused and (not live_stage or live_stage.get("key") not in ("pausing", "resuming", "stopping")):
            resolved_stage = {"key": "paused", "label": "Pausada", "cls": "warn", "code": None, "params": {}}
        elif live_stage is not None:
            resolved_stage = live_stage
        else:
            # Hydrate from HTTP project (supports status_params + detailed print_status 16..31)
            proj_params = project.get("status_params") if isinstance(project, dict) and isinstance(project.get("status_params"), dict) else {}
            if proj_params:
                resolved_stage = _resolve_work_report_stage(
                    proj_params.get("action_type"),
                    proj_params.get("status", 1),
                    {**proj_params, "print_status": job_status},
                )
            if resolved_stage is None and job_status is not None:
                resolved_stage = _resolve_stage_from_code(job_status, job_settings)
            if resolved_stage is None:
                resolved_stage = _resolve_stage_from_key(print_state, job_settings)

        if resolved_stage is not None:
            print_state = resolved_stage["key"]
        else:
            ps_low = str(print_state or "").strip().lower()
            # Never display "Pronta" / "free" while an active print is preparing/heating/purging!
            if ps_low in ("", "free", "idle", "ready", "1", "none", "stoped", "stopped", "updated"):
                if job_paused:
                    print_state = "paused"
                    resolved_stage = {"key": "paused", "label": "Pausada", "cls": "warn", "code": None, "params": {}}
                elif job_status == 4:
                    print_state = "downloading"
                    resolved_stage = {"key": "downloading", "label": "Baixando arquivo", "cls": "warn", "code": 4, "params": {}}
                elif job_status == 6 or (nozzle is not None and nozzle_target and nozzle < nozzle_target - 4) or (bed is not None and bed_target and bed < bed_target - 3):
                    if nozzle is not None and nozzle_target and nozzle < nozzle_target - 4:
                        print_state = "nozzle_heating"
                        resolved_stage = {
                            "key": "nozzle_heating",
                            "label": "Aquecendo bocal (%d°C)" % int(round(nozzle_target)),
                            "cls": "warn",
                            "code": 19,
                            "params": {"target_temp": nozzle_target},
                        }
                    elif bed is not None and bed_target and bed < bed_target - 3:
                        print_state = "hotbed_heating"
                        resolved_stage = {
                            "key": "hotbed_heating",
                            "label": "Aquecendo mesa (%d°C)" % int(round(bed_target)),
                            "cls": "warn",
                            "code": 16,
                            "params": {"target_temp": bed_target},
                        }
                    else:
                        print_state = "preheating"
                        resolved_stage = {"key": "preheating", "label": "Pré-aquecendo", "cls": "warn", "code": 6, "params": {}}
                elif (progress or 0) <= 0:
                    print_state = "preheating"
                    resolved_stage = {"key": "preheating", "label": "Preparando impressão", "cls": "warn", "code": 6, "params": {}}
                else:
                    print_state = "printing"
                    resolved_stage = {"key": "printing", "label": "Imprimindo", "cls": "ok", "code": 1, "params": {}}
    if not printing:
        progress = 0
        layer = None
        total_layers = None
        filename = ""
        remaining = None
        elapsed = None
        # Keep non-print filament/axis stages visible briefly (e.g. manual feed/retract while idle)
        if live_stage and (_now() - float(live_stage.get("ts") or 0.0)) < 25.0 and live_stage.get("key") in (
            "ace_filament_feeding", "extfilbox_filament_feeding",
            "ace_filament_unfeeding", "extfilbox_filament_unfeeding",
            "filament_cutting", "nozzle_purging", "nozzle_wiping",
            "wb2_status_filament_motion", "wb2_status_axis_move",
            "auto_leveling", "flow_calibrating", "frequency_sweeping", "z_offset_calibrating",
        ):
            resolved_stage = live_stage
            print_state = live_stage["key"]
        else:
            resolved_stage = None
            stage_history = []
            if str(print_state or "").strip().lower() in ("busy", "printing", "print", "1", "purging", "heating", "updated"):
                print_state = "free"
    else:
        if remaining is None:
            remaining = job_remaining
        if layer is None:
            layer = job_layer
        if total_layers is None:
            total_layers = job_total
        if elapsed is None:
            elapsed = job_elapsed

    # The cloud project omits total_layers on firmware that does not report it.
    # The file being printed usually sits in the watch folder, and its header
    # carries the layer count, so recover it there without any UI-thread I/O.
    if total_layers is None:
        wanted = {_gcode_key(filename), _gcode_key(job_file)}
        wanted.discard("")
        if wanted:
            for item in watch.get("files") or []:
                if (_gcode_key(item.get("name")) in wanted
                        and item.get("layers")):
                    total_layers = int(item["layers"])
                    break

    # A printer that reports curr_layer=0 for the whole job still has a usable
    # progress percentage. Estimate the layer from the confirmed layer count
    # and mark it so the dashboard can show the value as approximate.
    layer_estimated = False
    if (total_layers and progress is not None and progress > 0
            and (layer is None or layer <= 0)):
        layer = max(1, min(total_layers, int(round(
            total_layers * min(progress, 100.0) / 100.0))))
        layer_estimated = True

    # Firmware that reports remain_time=-1 still reports elapsed print_time and
    # progress. Extrapolating from those two gives a usable countdown.
    remaining_estimated = False
    if (remaining is None and elapsed is not None and progress is not None
            and printing):
        if progress >= 100:
            remaining = 0.0
        elif progress > 0:
            remaining = round(max(
                0.0, elapsed * (100.0 - progress) / progress), 1)
        if remaining is not None:
            remaining_estimated = True

    if job_paused:
        print_state = "paused"
    elif print_state is None and job_status is not None:
        print_state = {
            1: "printing", 4: "downloading", 5: "checking",
            6: "preheating", 7: "slicing",
        }.get(job_status, job_status)

    age = round(_now() - last_message, 1) if last_message else None
    # status/report is a ~5 minute heartbeat, not a stream; anything older than
    # two intervals is stale and must not be presented as live (design §3.5).
    stale = age is None or age > STALE_AFTER

    last_seen = printer.get("last_update_time")
    last_seen = round(last_seen / 1000.0, 0) if isinstance(last_seen, (int, float)) and last_seen else None

    online = printer.get("device_status") == 1
    control_busy = bool(_control_in_flight)
    can_control = bool(logged_in and online and job_active and not control_busy)
    project_age = round(_now() - project_ts, 1) if project_ts else None
    camera_age = round(_now() - camera_started, 1) if camera_started else None
    video_age = round(_now() - video_ts, 1) if video_ts else None

    raw = {}
    for name, payload in (("status", status_payload), ("print", print_payload)):
        if payload is None:
            continue
        try:
            text = json.dumps(payload, ensure_ascii=False)
        except Exception:
            text = str(payload)
        raw[name] = text[:3000]

    return {
        "type": "status",
        "login": logged_in,
        "email": email or "",
        "monitoring": monitoring,
        "printer": {
            "name": printer.get("name") or "",
            "model": printer.get("model") or "",
            "online": printer.get("device_status") == 1,
            "reason": printer.get("reason") or "",
            "last_seen": last_seen,
        },
        "mqtt": {
            "connected": connected,
            "error": mqtt_error,
            "last_message": age,
            "stale": stale,
        },
        "temps": {
            "nozzle": nozzle,
            "nozzle_target": nozzle_target,
            "bed": bed,
            "bed_target": bed_target,
        },
        "print": {
            "state": print_state,
            "stage": (
                {
                    "key": resolved_stage.get("key"),
                    "label": resolved_stage.get("label"),
                    "cls": resolved_stage.get("cls") or "warn",
                    "code": resolved_stage.get("code"),
                    "params": resolved_stage.get("params") or {},
                    "ts": round(float(resolved_stage.get("ts") or 0.0), 1) if resolved_stage.get("ts") else None,
                }
                if resolved_stage else None
            ),
            "stage_history": stage_history,
            "progress": progress,
            "layer": layer,
            "total_layers": total_layers,
            "layer_estimated": layer_estimated,
            "file": filename,
            "remaining": remaining,
            "remaining_estimated": remaining_estimated,
            "elapsed": elapsed,
        },
        "printing": printing,
        "job": {
            "known": project is not None,
            "id": project.get("id") if project else None,
            "file": job_file,
            "active": job_active,
            "paused": job_paused,
            "status": job_status,
            "progress": job_progress,
            "remaining": remaining if remaining is not None else job_remaining,
            "age": project_age,
            "error": project_error,
            "busy": control_busy,
            "can_pause": can_control and (job_status not in (2, 3, 4, 7)) and not job_paused,
            "can_resume": can_control and job_paused,
            "can_stop": can_control,
            "can_skip": bool(job_active and online and not control_busy),
            "skip": _wb_get_skip_snapshot(printer.get("id"), project.get("id") if project else None),
        },
        "watch": {
            "dir": watch["path"],
            "error": watch["error"],
            "allowed": watch["allowed"],
            "files": watch["files"],
            "scanning": watch["scanning"],
            "stalled": watch["stalled"],
            "status": watch["status"],
            "scan_age": watch["scan_age"],
        },
        "camera": {
            "state": camera_state,
            "error": camera_error,
            "available": bool(logged_in and online and monitoring),
            "age": camera_age,
            "last_report": video_age,
        },
        "upload": upload,
        "pending_print": (
            {"file_id": p_pending.get("file_id"), "name": p_pending.get("name")}
            if (p_pending := STATE.get_pending_print()) else None
        ),
        "bridge": bridge_status(),
        "notice": notice,
        "notice_error": notice_error,
        "device_info": {
            "firmware": (printer.get("version") or {}).get("firmware_version") if isinstance(printer.get("version"), dict) else "",
            "cn": printer.get("description") or "",
            "total_time": (printer.get("print_totaltime") or "").replace("hour", "h ").replace("min", "m").strip(),
            "print_count": printer.get("print_count"),
            "material_used": printer.get("material_used") or "",
        },
        "filaments": _extract_filaments(
            printer,
            _parse_json_str(project.get("slice_param")) if project else {},
            mqtt_mcb=_wb_mqtt_mcb,
            print_payload=print_payload,
            status_payload=status_payload,
            project=project,
            printing=printing,
        ),
        "job_preview": (
            _extract_job_preview(
                project,
                _parse_json_str(project.get("slice_param")) if project else {},
                _parse_json_str(project.get("slice_result")) if project else {},
            ) if printing else {
                "img": "",
                "used_g": None,
                "total_time": "",
                "model_size": "",
                "bed_type": _extract_job_preview(project, _parse_json_str(project.get("slice_param")) if project else {}, {}).get("bed_type", "") if project else "",
                "nozzle_label": _extract_job_preview(project, _parse_json_str(project.get("slice_param")) if project else {}, {}).get("nozzle_label", "") if project else "",
            }
        ),
        "controls": {
            "light_on": _wb_light_on,
            "speed_mode": _as_int(one(["print_speed_mode"], payloads)) or _wb_speed_mode,
            "fan_pct": _as_int(one(["fan_speed_pct", "fan_speed"], payloads)) if one(["fan_speed_pct", "fan_speed"], payloads) is not None else _wb_fan_pct,
        },
        "print_prefs": _get_wb_print_prefs(),
        "printer_files": _get_wb_files_snapshot(printer.get("id")),
        "updater": updater_status(),
        "raw": raw,
    }


def start_monitoring():
    with STATE.lock:
        if not STATE.is_logged_in():
            return False, "Sign in first: run the 'Anycubic Login' script or paste a token in the Config tab."
        if not STATE.printer:
            return False, "Select a printer first: run the 'Select Printer' script or use the dashboard button."
        existing = STATE.mqtt_service
    if existing is not None and existing.running:
        return True, "Monitoring already running."
    service = MqttService()
    with STATE.lock:
        STATE.mqtt_service = service
    return service.start()


def stop_monitoring():
    with STATE.lock:
        service = STATE.mqtt_service
    if service is None:
        return True, "Monitoring is not running."
    return service.stop()


# ============================================================================
# Camera: order 1001 / Agora or KVS WebRTC viewer
# ============================================================================

_webcam_lock = threading.RLock()
_webcam_session = None
_webcam_in_flight = False
_webcam_stops = 0
_webcam_generation = 0


def camera_open(printer_id=None):
    """Open the printer camera and return its stream credentials.

    Returns ``(session, error)``. ``session["mode"]`` is ``"agora"`` for the
    new shengwang service or ``"kvs"`` for the legacy AWS path. The order is
    read-only with respect to the print: it only makes the camera available
    to a viewer.
    """
    with STATE.lock:
        token = STATE.workbench_token
        printer = dict(STATE.printer or {})
    if not token:
        return None, "Sign in first: the camera needs a cloud session."
    try:
        pid = int(printer_id or printer.get("id") or 0)
    except Exception:
        pid = 0
    if not pid:
        return None, "Select a printer first."
    try:
        # Both details are load-bearing and fail only as the misleading
        # "Video service upgraded. Update the slicer to enable." message:
        # order_id is a string, and shengwang_rtc_support is top-level.
        response = _http_json(
            "POST", SEND_ORDER_PATH,
            {
                "order_id": str(CAMERA_OPEN_ORDER),
                "printer_id": pid,
                "shengwang_rtc_support": True,
            },
            token=token, timeout=30,
        )
    except Exception as exc:
        return None, "Camera request failed: %s" % exc
    if response.get("code") != 1:
        return None, "The printer rejected the camera request: %s" % (
            response.get("msg") or "unknown error")
    data = response.get("data") or {}
    try:
        agora = _agora_credentials(data, pid)
    except Exception as exc:
        return None, str(exc)
    if agora is not None:
        return {
            "printer_id": pid,
            "msgid": data.get("msgid") or agora.msgid,
            "mode": "agora",
            "credentials": agora,
        }, ""
    if not data.get("token"):
        # The cloud says "Operation successful" but omits the credential
        # block when another session (the slicer or the phone app) already
        # holds the printer's camera.
        detail = response.get("msg") or ""
        if detail and "upgraded" in detail.lower():
            return None, detail
        return None, (
            "The printer returned no camera credentials. If Anycubic "
            "Slicer Next or the phone app is showing this camera, close it "
            "and try again; otherwise the printer may not have a camera.")
    try:
        creds = _camera_credentials(data.get("token") or {})
    except Exception as exc:
        detail = response.get("msg") or ""
        if detail and "upgraded" in detail.lower():
            return None, detail
        return None, str(exc)
    return {
        "printer_id": pid,
        "msgid": data.get("msgid") or "",
        "mode": "kvs",
        "credentials": creds,
    }, ""


def camera_close(printer_id=None, timeout=20):
    """Close the printer camera session (order 1002). Best effort."""
    with STATE.lock:
        token = STATE.workbench_token
        printer = dict(STATE.printer or {})
    try:
        pid = int(printer_id or printer.get("id") or 0)
    except Exception:
        pid = 0
    if not token or not pid:
        return False, "No camera session to close."
    try:
        response = _http_json(
            "POST", SEND_ORDER_PATH,
            {"order_id": CAMERA_CLOSE_ORDER, "printer_id": pid},
            token=token, timeout=timeout,
        )
    except Exception as exc:
        return False, "Could not close the camera: %s" % exc
    if response.get("code") != 1:
        return False, "Could not close the camera: %s" % (
            response.get("msg") or "unknown error")
    return True, "Camera closed."


def webcam_start(page=None):
    """Open the camera and return the viewer configuration for its service.

    Returns ``(ok, message, config)``. ``config["mode"]`` selects the
    dashboard player: ``"kvs"`` uses the legacy AWS signaling URL, ``"agora"``
    asks the page for an SDP offer and lets the plugin broker the Agora join.
    ``page`` is kept so the Agora session can post frames back to the
    dashboard that asked for the stream.
    """
    global _webcam_in_flight, _webcam_session, _webcam_generation

    with _webcam_lock:
        if _webcam_in_flight:
            return False, "The camera is already starting.", None
        _webcam_in_flight = True

    generation = None
    try:
        # A stop releases the printer camera with order 1002. Do not open a
        # new session until that request has finished, or the old close could
        # arrive after the new open and kill the new stream.
        deadline = time.monotonic() + 15.0
        while True:
            with _webcam_lock:
                stopping = _webcam_stops > 0
            if not stopping:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "The camera is still stopping. Try again in a moment.")
            time.sleep(0.1)

        with _webcam_lock:
            _webcam_generation += 1
            generation = _webcam_generation
            previous = _webcam_session
            _webcam_session = None

        with STATE.lock:
            logged_in = STATE.is_logged_in()
            printer = dict(STATE.printer or {})
            service = STATE.mqtt_service
            mqtt_connected = STATE.mqtt_connected
            state = STATE.camera_state
        if not logged_in:
            raise RuntimeError(
                "Sign in first: the camera needs a cloud session.")
        if not printer.get("id") or not printer.get("key"):
            raise RuntimeError("Select a printer first.")
        if service is None or not service.running:
            raise RuntimeError(
                "Start monitoring first. The camera uses the cloud "
                "session that monitoring keeps alive.")

        with STATE.lock:
            STATE.camera_state = "starting"
            STATE.camera_error = ""
            STATE.camera_started = 0.0

        # Reconnecting replaces any previous camera session cleanly. Only the
        # legacy KVS path uses the MQTT start/stopCapture handshake.
        if previous is not None or state in ("starting", "connecting", "live"):
            previous_mode = (previous or {}).get("mode", "kvs")
            previous_worker = (previous or {}).get("agora")
            if previous_worker is not None:
                try:
                    previous_worker.stop()
                except Exception:
                    pass
            if previous_mode == "kvs":
                try:
                    service.publish_video("stopCapture")
                except Exception:
                    pass
            try:
                camera_close(printer.get("id"), timeout=10)
            except Exception:
                pass

        opened, error = camera_open(printer.get("id"))
        if not opened:
            raise RuntimeError(error)
        mode = opened.get("mode") or "kvs"
        creds = opened["credentials"]

        if mode == "agora":
            # The camera order itself makes the printer join the Agora
            # channel. No MQTT startCapture is involved.
            with _webcam_lock:
                cancelled = generation != _webcam_generation
                if not cancelled:
                    _webcam_session = {
                        "printer_id": opened["printer_id"],
                        "order_msgid": opened["msgid"],
                        "started": _now(),
                        "mode": "agora",
                        "credentials": creds,
                        "agora": None,
                        "page": page,
                    }
                    with STATE.lock:
                        STATE.camera_state = "connecting"
                        STATE.camera_started = _now()
                        STATE.camera_error = ""
            if cancelled:
                try:
                    camera_close(printer.get("id"))
                except Exception:
                    pass
                raise RuntimeError("Camera start was cancelled.")
            return True, "Camera opened. Waiting for the first frame…", {
                "mode": "agora",
                # The join can wait up to 20 s for the gateway and another
                # 10 s for the printer to announce its stream.
                "first_frame_timeout": 45000,
            }

        if not mqtt_connected:
            try:
                camera_close(printer.get("id"))
            except Exception:
                pass
            raise RuntimeError(
                "MQTT is not connected yet. Wait for the dashboard to go "
                "live, then start the camera.")

        try:
            channel_arn = _kvs_channel_arn(printer.get("key"), creds)
            endpoint = _kvs_wss_endpoint(channel_arn, creds)
            client_id = "viewer-" + uuid.uuid4().hex
            wss_url = _aws_presign_url(
                endpoint,
                {"X-Amz-ChannelARN": channel_arn,
                 "X-Amz-ClientId": client_id},
                creds["region"], KVS_SERVICE, creds,
            )
        except Exception:
            try:
                camera_close(printer.get("id"))
            except Exception:
                pass
            raise

        with _webcam_lock:
            cancelled = generation != _webcam_generation
        if cancelled:
            try:
                camera_close(printer.get("id"))
            except Exception:
                pass
            raise RuntimeError("Camera start was cancelled.")

        ok, message = service.publish_video("startCapture")
        if not ok:
            try:
                camera_close(printer.get("id"))
            except Exception:
                pass
            raise RuntimeError(
                "Could not ask the printer to start streaming: %s" % message)

        with _webcam_lock:
            cancelled = generation != _webcam_generation
            if not cancelled:
                _webcam_session = {
                    "printer_id": opened["printer_id"],
                    "order_msgid": opened["msgid"],
                    "started": _now(),
                    "mode": "kvs",
                    "channel_arn": channel_arn,
                    "client_id": client_id,
                }
                # Publish "connecting" while still holding the start lock so
                # a concurrent webcam_stop() cannot leave a stale state behind.
                with STATE.lock:
                    STATE.camera_state = "connecting"
                    STATE.camera_started = _now()
                    STATE.camera_error = ""
        if cancelled:
            try:
                service.publish_video("stopCapture")
            except Exception:
                pass
            try:
                camera_close(printer.get("id"))
            except Exception:
                pass
            raise RuntimeError("Camera start was cancelled.")

        return True, "Camera opened. Waiting for the first frame…", {
            "mode": "kvs",
            "wss_url": wss_url,
            "ice_servers": [dict(item) for item in KVS_STUN_SERVERS],
            "expires_in": KVS_WSS_EXPIRES,
            "first_frame_timeout": int(CAMERA_FIRST_FRAME_TIMEOUT * 1000),
            "client_id": client_id,
        }
    except Exception as exc:
        with _webcam_lock:
            current = generation is None or generation == _webcam_generation
            if current:
                _webcam_session = None
        if current:
            with STATE.lock:
                STATE.camera_state = "error"
                STATE.camera_error = str(exc)
                STATE.camera_started = 0.0
        return False, str(exc), None
    finally:
        with _webcam_lock:
            _webcam_in_flight = False


def webcam_agora_offer(sdp):
    """Start an Agora session for the browser's SDP offer."""
    with _webcam_lock:
        session = _webcam_session
        generation = _webcam_generation
        if not session or session.get("mode") != "agora":
            return False, "The camera is not waiting for an Agora offer."
        page = session.get("page")
        if page is None:
            return False, "The camera dashboard is no longer available."
        credentials = session.get("credentials")
        previous = session.get("agora")
        if previous is not None:
            try:
                previous.stop()
            except Exception:
                pass
        worker = AgoraSession(page, credentials, sdp, generation)
        session["agora"] = worker

    worker.start()
    return True, "Agora session started."


def webcam_agora_feed(data):
    """Route one gateway frame from the dashboard to the active session."""
    with _webcam_lock:
        session = _webcam_session
        worker = session.get("agora") if session else None
    if worker is not None:
        worker.feed(data)


def webcam_stop():
    """Stop the video push and close the camera session. Idempotent."""
    global _webcam_session, _webcam_generation, _webcam_stops

    with _webcam_lock:
        _webcam_generation += 1
        generation = _webcam_generation
        _webcam_stops += 1
        session = _webcam_session
        _webcam_session = None
    try:
        with STATE.lock:
            printer = dict(STATE.printer or {})
            service = STATE.mqtt_service
            active = STATE.camera_state in ("starting", "connecting", "live")

        if not active and session is None:
            # Nothing to stop, but still make sure no stale camera error is
            # left behind after a failed start.
            with _webcam_lock:
                current = generation == _webcam_generation
            if current:
                with STATE.lock:
                    STATE.camera_state = "idle"
                    STATE.camera_error = ""
                    STATE.camera_started = 0.0
            return True, "The camera is not running."

        mode = (session or {}).get("mode", "kvs")
        worker = (session or {}).get("agora")
        if worker is not None:
            try:
                worker.stop()
            except Exception:
                pass
        if mode == "kvs" and service is not None and service.running:
            try:
                service.publish_video("stopCapture")
            except Exception:
                pass
        if printer.get("id"):
            try:
                camera_close(printer.get("id"), timeout=10)
            except Exception:
                pass

        with _webcam_lock:
            current = generation == _webcam_generation
        if current:
            with STATE.lock:
                STATE.camera_state = "idle"
                STATE.camera_error = ""
                STATE.camera_started = 0.0
        return True, "Camera stopped."
    finally:
        with _webcam_lock:
            _webcam_stops -= 1


def webcam_mark_viewing():
    """The dashboard decoded the first video frame."""
    with STATE.lock:
        if STATE.camera_state in ("starting", "connecting", "live"):
            STATE.camera_state = "live"
            STATE.camera_error = ""
            if not STATE.camera_started:
                STATE.camera_started = _now()


def webcam_active():
    with STATE.lock:
        return STATE.camera_state in ("starting", "connecting", "live")


# ============================================================================
# HTML pages
# ============================================================================

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="pt-BR" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Anycubic Cloud Workbench</title>
<style>
  :root,
  [data-theme="dark"] {
    color-scheme: dark;
    --bg: #151517;
    --sidebar: #1a1a1d;
    --surface: #202023;
    --surface-2: #28282c;
    --surface-hover: #2b2b30;
    --surface-active: #35353a;
    --border: #343439;
    --border-subtle: #2a2a2f;
    --fg: #ededef;
    --fg-secondary: #b4b4ba;
    --fg-muted: #8c8c94;
    --accent: #00796b;
    --accent-hover: #006458;
    --accent-fg: #ffffff;
    --accent-soft: rgba(0, 150, 136, 0.16);
    --accent-text: #4dd0c4;
    --thermal-hot: #e07a38;
    --thermal-bed: #4ea1d3;
    --warn-soft: rgba(217, 155, 38, 0.14);
    --warn-border: rgba(217, 155, 38, 0.42);
    --warn-text: #eab656;
    --danger: #c93737;
    --danger-hover: #ad2c2c;
    --danger-soft: rgba(201, 55, 55, 0.15);
    --danger-border: rgba(201, 55, 55, 0.44);
    --danger-text: #f28b8b;
    --input-bg: #151517;
    --ok: #3fb950;
    --cam-bg: #0f0f10;
    --spool-rim: #48484f;
    --spool-empty: #2f2f34;
    --scroll-track: #1a1a1d;
    --scroll-thumb: #3c3c40;
    --scroll-thumb-hover: #525258;
  }

  [data-theme="light"] {
    color-scheme: light;
    --bg: #f3f3f5;
    --sidebar: #eaeaeD;
    --surface: #ffffff;
    --surface-2: #f6f6f9;
    --surface-hover: #ececf0;
    --surface-active: #e0e0e6;
    --border: #c5c5ce;
    --border-subtle: #dcdce2;
    --fg: #18181b;
    --fg-secondary: #383840;
    --fg-muted: #55555f;
    --accent: #00796b;
    --accent-hover: #006458;
    --accent-fg: #ffffff;
    --accent-soft: rgba(0, 121, 107, 0.11);
    --accent-text: #006458;
    --thermal-hot: #d45b17;
    --thermal-bed: #1d7db8;
    --warn-soft: rgba(202, 138, 4, 0.11);
    --warn-border: rgba(202, 138, 4, 0.38);
    --warn-text: #9a6700;
    --danger: #c62828;
    --danger-hover: #a61e1e;
    --danger-soft: rgba(198, 40, 40, 0.09);
    --danger-border: rgba(198, 40, 40, 0.34);
    --danger-text: #b71c1c;
    --input-bg: #f4f4f7;
    --ok: #1a7f37;
    --cam-bg: #121214;
    --spool-rim: #c4c4cc;
    --spool-empty: #e4e4e9;
    --scroll-track: #f3f3f5;
    --scroll-thumb: #c8c8ce;
    --scroll-thumb-hover: #a4a4ae;
  }

  * { box-sizing: border-box; }
  ::selection { background: var(--accent-soft); color: var(--fg); }

  ::-webkit-scrollbar { width: 7px; height: 7px; }
  ::-webkit-scrollbar-track { background: var(--scroll-track); }
  ::-webkit-scrollbar-thumb { background: var(--scroll-thumb); border-radius: 4px; }
  ::-webkit-scrollbar-thumb:hover { background: var(--scroll-thumb-hover); }

  html, body {
    margin: 0;
    padding: 0;
    min-height: 100%;
    background: var(--bg);
    color: var(--fg);
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, -apple-system, sans-serif;
    font-size: 13px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }

  .num { font-variant-numeric: tabular-nums; }
  .muted { color: var(--fg-muted); font-size: 12px; }
  .secondary { color: var(--fg-secondary); font-size: 12px; }
  .sr-hidden { display: none !important; }

  /* ---- Native Studio Shell (Zero-Scroll Full HD) ---- */
  .shell {
    display: grid;
    grid-template-columns: 222px minmax(0, 1fr);
    height: 100vh;
    overflow: hidden;
  }

  /* ---- Left Sidebar ---- */
  .rail {
    background: var(--sidebar);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
    overflow-y: auto;
  }

  .rail-section {
    padding: 11px 14px;
    border-bottom: 1px solid var(--border-subtle);
  }
  .rail-section:last-child { border-bottom: 0; }

  .rail-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    margin-bottom: 8px;
  }

  .rail-title {
    margin: 0;
    font-size: 12px;
    font-weight: 600;
    color: var(--fg-secondary);
  }

  .printer-item {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 2px 0;
  }

  .printer-thumb {
    width: 48px;
    height: 48px;
    object-fit: contain;
    flex-shrink: 0;
  }

  .printer-meta { min-width: 0; flex: 1 1 auto; }

  h1#printerName {
    margin: 0;
    font-size: 13.5px;
    font-weight: 650;
    color: var(--fg);
    line-height: 1.25;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .printer-sub {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-top: 4px;
  }

  .status-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--fg-muted);
    flex-shrink: 0;
  }
  .status-dot.ok { background: var(--accent-text); }
  .status-dot.warn { background: var(--warn-text); }
  .status-dot.err { background: var(--danger); }

  .kv-list { display: flex; flex-direction: column; }

  .kv-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 2px;
    border-bottom: 1px solid var(--border-subtle);
    font-size: 12px;
  }
  .kv-row:last-child { border-bottom: 0; padding-bottom: 2px; }
  .kv-k { color: var(--fg-muted); flex-shrink: 0; }
  .kv-v {
    color: var(--fg);
    font-weight: 500;
    text-align: right;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .kv-v.mono {
    font-family: "Cascadia Mono", "Consolas", ui-monospace, monospace;
    font-size: 11.5px;
  }

  .rail-footer {
    margin-top: auto;
    padding: 10px 14px;
    border-top: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 7px;
  }

  .bridge-mini {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }

  .account-line {
    font-size: 11.5px;
    color: var(--fg-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  /* ---- Main Area ---- */
  .main {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
    height: 100vh;
    overflow: hidden;
    background: var(--surface);
  }

  .banner-zone { padding: 0 16px; flex-shrink: 0; }

  #notice {
    position: fixed;
    bottom: 14px;
    right: 16px;
    max-width: 420px;
    z-index: 950;
    padding: 8px 13px;
    border-radius: 6px;
    font-size: 12px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
    pointer-events: none;
    display: none;
  }
  #notice.info {
    display: block;
    background: var(--surface);
    border: 1px solid rgba(0, 150, 136, 0.45);
    color: var(--accent-text);
  }
  #notice.error {
    display: block;
    background: var(--surface);
    border: 1px solid var(--danger-border);
    color: var(--danger-text);
  }

  #picker, #signinBlock {
    margin: 8px 16px 0;
    padding: 10px 12px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    display: none;
    flex-shrink: 0;
  }

  .printer-choice {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 7px 10px;
    margin-top: 5px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 5px;
    color: var(--fg);
    text-align: left;
    cursor: pointer;
  }
  .printer-choice:hover { background: var(--surface-hover); }

  /* ---- 2-Column Zero-Scroll Studio Workspace ---- */
  .workspace-grid {
    flex: 1 1 auto;
    min-height: 0;
    display: grid;
    grid-template-columns: minmax(0, 1.34fr) minmax(375px, 1fr);
    overflow: hidden;
  }

  .col-left {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
    border-right: 1px solid var(--border);
    overflow: hidden;
  }

  .col-right {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
    overflow-y: auto;
  }

  .zone {
    padding: 12px 16px;
    min-width: 0;
    display: flex;
    flex-direction: column;
  }

  .zone-cam {
    flex: 1 1 auto;
    min-height: 0;
    padding: 11px 16px 9px;
  }

  .left-bottom {
    display: grid;
    grid-template-columns: minmax(0, 1.04fr) minmax(0, 1fr);
    border-top: 1px solid var(--border);
    flex-shrink: 0;
  }

  .zone-div { border-right: 1px solid var(--border); }
  .zone-sep { border-bottom: 1px solid var(--border); }

  .pane-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 8px;
    flex-wrap: wrap;
  }

  .pane-title {
    margin: 0;
    font-size: 13px;
    font-weight: 600;
    color: var(--fg);
    letter-spacing: -0.01em;
  }

  .row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .row-between { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }

  /* Camera */
  .cam-wrap {
    position: relative;
    background: var(--cam-bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    overflow: hidden;
    flex: 1 1 auto;
    min-height: 180px;
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  #camVideo {
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
  }

  .cam-placeholder {
    position: absolute;
    inset: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 8px;
    text-align: center;
    padding: 16px;
    color: #9c9ca4;
    font-size: 12px;
  }

  .cam-foot {
    margin-top: 6px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
    flex-shrink: 0;
  }

  /* Active Job + Real 3D Model Thumbnail */
  .job-hero {
    display: flex;
    align-items: center;
    gap: 12px;
    margin-bottom: 10px;
  }

  .job-thumb-box {
    width: 72px;
    height: 72px;
    border-radius: 6px;
    background: var(--bg);
    border: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    overflow: hidden;
    position: relative;
  }

  #jobThumb {
    width: 66px;
    height: 66px;
    object-fit: contain;
    display: none;
  }

  .job-thumb-empty {
    color: var(--fg-muted);
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .job-main {
    min-width: 0;
    flex: 1 1 auto;
  }

  .job-file {
    font-size: 13px;
    font-weight: 600;
    color: var(--fg);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .job-submeta {
    margin-top: 2px;
    font-size: 11.5px;
    color: var(--fg-muted);
  }

  .job-pct-row {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
    margin-top: 6px;
    margin-bottom: 4px;
  }

  .job-pct {
    font-size: 20px;
    font-weight: 650;
    letter-spacing: -0.025em;
    line-height: 1;
    color: var(--fg);
  }

  .bar {
    height: 5px;
    border-radius: 3px;
    background: var(--border);
    overflow: hidden;
  }
  .bar > div {
    height: 100%;
    width: 0%;
    background: var(--accent);
    transition: width 280ms cubic-bezier(0.16, 1, 0.3, 1);
  }

  .stage-track {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px;
    margin-top: 8px;
    padding: 6px 8px;
    border-radius: 6px;
    background: var(--surface-2);
    border: 1px solid var(--border-subtle);
    font-size: 11px;
    line-height: 1.3;
  }
  .stage-chip {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 6px;
    border-radius: 4px;
    color: var(--fg-muted);
    background: transparent;
    white-space: nowrap;
  }
  .stage-chip.active {
    color: var(--fg);
    font-weight: 600;
    background: rgba(245, 158, 11, 0.16);
    border: 1px solid rgba(245, 158, 11, 0.35);
  }
  .stage-chip.active.ok {
    background: rgba(0, 184, 148, 0.16);
    border-color: rgba(0, 184, 148, 0.38);
  }
  .stage-chip-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
    opacity: 0.9;
  }
  .stage-sep {
    color: var(--fg-muted);
    opacity: 0.5;
    user-select: none;
  }

  .job-stats {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
    padding: 8px 0;
    border-top: 1px solid var(--border-subtle);
    border-bottom: 1px solid var(--border-subtle);
  }

  .stat-k { font-size: 11px; color: var(--fg-muted); }
  .stat-v { font-size: 13px; font-weight: 600; color: var(--fg); margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  .job-controls {
    display: flex;
    align-items: center;
    gap: 7px;
    margin-top: 10px;
    flex-wrap: wrap;
  }

  /* Thermal & Print Controls (Right Column Middle) */
  .thermals {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 14px;
    padding-bottom: 10px;
    border-bottom: 1px solid var(--border-subtle);
  }

  .thermal-unit { min-width: 0; }
  .thermal-top { display: flex; align-items: baseline; justify-content: space-between; gap: 4px; }
  .thermal-label { font-size: 12px; color: var(--fg-secondary); font-weight: 500; }
  .thermal-val {
    font-size: 19px;
    font-weight: 650;
    letter-spacing: -0.02em;
    color: var(--fg);
    margin: 2px 0 4px;
    line-height: 1.1;
  }
  .thermal-val small { font-size: 12px; font-weight: 500; color: var(--fg-muted); margin-left: 1px; }

  .thermal-track {
    height: 3px;
    border-radius: 2px;
    background: var(--border);
    overflow: hidden;
    margin-bottom: 6px;
  }
  .thermal-fill { height: 100%; width: 0%; transition: width 260ms ease; }
  .thermal-fill.nozzle { background: var(--thermal-hot); }
  .thermal-fill.bed { background: var(--thermal-bed); }

  .temp-set-row {
    display: flex;
    align-items: center;
    gap: 5px;
  }

  input[type="number"] {
    width: 60px;
    padding: 3px 6px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: var(--input-bg);
    color: var(--fg);
    font-family: inherit;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
  }

  .fan-custom-row {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 6px;
  }

  .fan-custom-row input[type="range"] {
    flex: 1;
    min-width: 80px;
    accent-color: var(--accent);
    cursor: pointer;
    height: 4px;
  }

  .ctrl-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 2px;
    border-bottom: 1px solid var(--border-subtle);
    flex-wrap: wrap;
  }
  .ctrl-row:last-child { border-bottom: 0; padding-bottom: 2px; }

  .seg-group {
    display: inline-flex;
    border: 1px solid var(--border);
    border-radius: 5px;
    overflow: hidden;
  }
  .seg-group button {
    border: 0;
    border-right: 1px solid var(--border);
    border-radius: 0;
    padding: 4px 9px;
    background: transparent;
    color: var(--fg-secondary);
    font-size: 11.5px;
  }
  .seg-group button:last-child { border-right: 0; }
  .seg-group button:hover:not(:disabled) { background: var(--surface-hover); color: var(--fg); }
  .seg-group button.active {
    background: var(--accent);
    color: var(--accent-fg);
  }

  /* Plate & Calibration Zone (Right Column Bottom) */
  .plate-seg {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    border: 1px solid var(--border);
    border-radius: 5px;
    overflow: hidden;
    margin-bottom: 9px;
  }
  .plate-seg button {
    border: 0;
    border-right: 1px solid var(--border);
    border-radius: 0;
    padding: 5px 6px;
    background: transparent;
    color: var(--fg-secondary);
    font-size: 11.5px;
  }
  .plate-seg button:last-child { border-right: 0; }
  .plate-seg button:hover:not(:disabled) { background: var(--surface-hover); color: var(--fg); }
  .plate-seg button.active {
    background: var(--accent);
    color: var(--accent-fg);
  }

  .calib-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 6px;
  }

  .calib-toggle {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    padding: 6px 6px;
    border-radius: 5px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--fg-secondary);
    font-size: 11.5px;
    font-weight: 550;
    cursor: pointer;
    user-select: none;
    transition: background 140ms ease, border-color 140ms ease, color 140ms ease;
  }
  .calib-toggle:hover { background: var(--surface-hover); color: var(--fg); }
  .calib-toggle.active {
    background: var(--accent-soft);
    border-color: var(--accent);
    color: var(--accent-text);
  }
  .calib-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--border);
    flex-shrink: 0;
  }
  .calib-toggle.active .calib-dot { background: var(--accent-text); }

  /* Filaments (4 Real Kobra X Spools — Clean, Modal-Edited) */
  .spools-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 6px;
    padding: 2px 0 6px;
  }

  .spool-slot {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 3px;
    padding: 5px 3px;
    border-radius: 6px;
    border: 1px solid transparent;
    cursor: pointer;
    background: transparent;
    transition: background 140ms ease, border-color 140ms ease;
  }
  .spool-slot:hover { background: var(--surface-hover); }
  .spool-slot.selected { border-color: var(--accent); background: var(--accent-soft); }

  .spool-svg { width: 42px; height: 50px; display: block; }
  .spool-mat { font-size: 11.5px; font-weight: 600; color: var(--fg); }
  .spool-idx {
    width: 18px;
    height: 18px;
    border-radius: 50%;
    border: 1px solid var(--border);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 11px;
    color: var(--fg-secondary);
    font-variant-numeric: tabular-nums;
  }
  .spool-slot.active-feed {
    border-color: var(--ok, #2ea043);
    box-shadow: inset 0 0 0 1px rgba(46, 160, 67, 0.35);
    position: relative;
  }
  .spool-slot.active-feed .spool-idx {
    background: var(--ok, #2ea043);
    border-color: var(--ok, #2ea043);
    color: #fff;
    font-weight: 700;
  }
  .spool-slot.in-job:not(.active-feed) .spool-idx {
    border-color: var(--accent);
    color: var(--accent);
    font-weight: 600;
  }
  .spool-badge {
    font-size: 9.5px;
    line-height: 1;
    padding: 2px 5px;
    border-radius: 999px;
    font-weight: 600;
    letter-spacing: 0.02em;
  }
  .spool-badge.active {
    background: rgba(46, 160, 67, 0.18);
    color: var(--ok, #2ea043);
  }
  .spool-badge.in-job {
    background: var(--accent-soft);
    color: var(--accent);
  }

  .extruder-bar {
    margin-top: auto;
    padding-top: 8px;
    border-top: 1px solid var(--border-subtle);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    flex-wrap: wrap;
  }

  input[type="color"] {
    width: 34px;
    height: 30px;
    padding: 2px;
    border-radius: 5px;
    border: 1px solid var(--border);
    background: var(--input-bg);
    cursor: pointer;
  }

  select {
    padding: 5px 9px;
    border-radius: 5px;
    border: 1px solid var(--border);
    background-color: var(--input-bg);
    color: var(--fg);
    font-family: inherit;
    font-size: 12px;
  }
  select option {
    background-color: var(--surface);
    color: var(--fg);
  }

  .swatches {
    display: flex;
    align-items: center;
    gap: 7px;
    flex-wrap: wrap;
  }

  .swatch {
    width: 22px;
    height: 22px;
    padding: 0;
    border-radius: 50%;
    border: 1.5px solid var(--border);
    cursor: pointer;
    flex-shrink: 0;
  }
  .swatch:hover { transform: scale(1.12); border-color: var(--fg); }

  /* Axis Movement & Home Pad (Compact) */
  .motion-grid {
    display: grid;
    grid-template-columns: 1fr auto;
    gap: 12px;
    align-items: center;
    margin-top: 2px;
  }

  .xy-pad {
    display: grid;
    grid-template-columns: repeat(3, 40px);
    grid-template-rows: repeat(3, 31px);
    gap: 5px;
    justify-content: center;
  }

  .z-pad {
    display: flex;
    flex-direction: column;
    gap: 5px;
    width: 52px;
  }

  .pad-btn {
    padding: 0;
    height: 31px;
    width: 100%;
    font-size: 11.5px;
    font-weight: 600;
  }

  .home-row {
    margin-top: 8px;
    padding-top: 7px;
    border-top: 1px solid var(--border-subtle);
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }

  /* ---- Clickable Device Cards (Placa & Bocal in Left Rail) ---- */
  .dev-cards {
    display: flex;
    flex-direction: column;
    gap: 6px;
    margin-top: 8px;
  }
  .dev-card {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 10px;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--fg);
    text-align: left;
    cursor: pointer;
    transition: background 140ms ease, border-color 140ms ease;
  }
  .dev-card:hover { background: var(--surface-hover); border-color: var(--accent); }
  .dev-card-meta { min-width: 0; flex: 1 1 auto; display: flex; flex-direction: column; gap: 2px; }
  .dev-card-lbl {
    font-size: 11px;
    color: var(--fg-muted);
    display: flex;
    align-items: center;
    gap: 5px;
  }
  .dev-card-val {
    font-size: 12px;
    font-weight: 600;
    color: var(--fg);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .dev-card-chev { color: var(--fg-muted); font-size: 15px; line-height: 1; flex-shrink: 0; }

  /* ---- 3 Feature Nav Buttons under Print Controls ---- */
  .ctrl-actions {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
    margin-top: 10px;
    padding-top: 10px;
    border-top: 1px dashed var(--border);
  }
  .ctrl-nav-btn {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    padding: 9px 10px;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--fg);
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    text-align: left;
    min-width: 0;
  }
  .ctrl-nav-btn:hover:not(:disabled) { background: var(--surface-hover); border-color: var(--accent); }
  .ctrl-nav-btn.has-active { border-color: var(--accent); background: var(--accent-soft); color: var(--accent-text); }
  .ctrl-nav-btn span.lbl { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .ctrl-nav-btn span.chev { color: var(--fg-muted); font-size: 14px; flex-shrink: 0; }

  /* ---- Circular Anycubic D-Pad + Z Pill + Extruder Column ---- */
  .motion-wrap {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-top: 4px;
    flex: 1 1 auto;
  }
  .motion-left {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 10px;
    flex: 1 1 auto;
  }
  .side-home-col {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .round-icon-btn {
    width: 34px;
    height: 34px;
    padding: 0;
    border-radius: 50%;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--accent-text);
    font-size: 10.5px;
    font-weight: 700;
  }
  .round-icon-btn:hover:not(:disabled) { background: var(--surface-hover); border-color: var(--accent); }

  .dpad-ring {
    position: relative;
    width: 118px;
    height: 118px;
    border-radius: 50%;
    background: var(--bg);
    border: 1px solid var(--border);
    flex-shrink: 0;
    box-shadow: inset 0 1px 4px rgba(0, 0, 0, 0.22);
  }
  .dpad-btn {
    position: absolute;
    background: transparent;
    border: 0;
    color: var(--fg-secondary);
    font-size: 11px;
    font-weight: 650;
    padding: 0;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    transition: color 120ms ease, background 120ms ease;
  }
  .dpad-btn:hover:not(:disabled) { color: var(--fg); background: var(--surface-hover); }
  .dpad-up    { top: 2px; left: 32px; width: 52px; height: 34px; border-radius: 26px 26px 8px 8px; }
  .dpad-down  { bottom: 2px; left: 32px; width: 52px; height: 34px; border-radius: 8px 8px 26px 26px; }
  .dpad-left  { left: 2px; top: 32px; width: 34px; height: 52px; border-radius: 26px 8px 8px 26px; }
  .dpad-right { right: 2px; top: 32px; width: 34px; height: 52px; border-radius: 8px 26px 26px 8px; }
  .dpad-center {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    width: 44px;
    height: 44px;
    border-radius: 50%;
    padding: 0;
    background: var(--surface);
    border: 1.5px solid var(--border);
    color: var(--accent-text);
    box-shadow: 0 2px 6px rgba(0, 0, 0, 0.24);
  }
  .dpad-center:hover:not(:disabled) { background: var(--accent); border-color: var(--accent); color: #ffffff; }

  .z-pill {
    display: flex;
    flex-direction: column;
    border-radius: 18px;
    border: 1px solid var(--border);
    background: var(--bg);
    overflow: hidden;
    width: 38px;
    flex-shrink: 0;
  }
  .z-pill button {
    border: 0;
    border-bottom: 1px solid var(--border-subtle);
    border-radius: 0;
    background: transparent;
    color: var(--fg-secondary);
    height: 36px;
    padding: 0;
    font-size: 11px;
    font-weight: 650;
  }
  .z-pill button:last-child { border-bottom: 0; }
  .z-pill button:hover:not(:disabled) { background: var(--surface-hover); color: var(--fg); }
  .z-pill button.z-home { color: var(--accent-text); }

  .extruder-col {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 5px;
    padding-left: 12px;
    border-left: 1px dashed var(--border);
    min-width: 68px;
    flex-shrink: 0;
  }
  .extruder-title { font-size: 11px; font-weight: 600; color: var(--fg-secondary); margin-bottom: 1px; }
  .extruder-btn {
    width: 40px;
    height: 28px;
    padding: 0;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--fg);
  }
  .extruder-btn:hover:not(:disabled) { background: var(--surface-hover); border-color: var(--accent); color: var(--accent-text); }
  .extruder-head {
    width: 32px;
    height: 44px;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  /* ---- Toggle Switches, Calibration Cards, Plate & Nozzle Cards ---- */
  .toggle-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding: 11px 13px;
    border-radius: 8px;
    border: 1px solid var(--border-subtle);
    background: var(--bg);
  }
  .toggle-info { min-width: 0; flex: 1 1 auto; }
  .toggle-title { font-size: 12.5px; font-weight: 600; color: var(--fg); display: flex; align-items: center; gap: 6px; }
  .toggle-desc { font-size: 11.5px; color: var(--fg-muted); margin-top: 3px; line-height: 1.35; }

  .switch {
    position: relative;
    display: inline-block;
    width: 38px;
    height: 22px;
    flex-shrink: 0;
    cursor: pointer;
  }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute;
    inset: 0;
    background: var(--border);
    border-radius: 22px;
    transition: background 160ms ease;
  }
  .slider:before {
    content: "";
    position: absolute;
    width: 16px;
    height: 16px;
    left: 3px;
    top: 3px;
    border-radius: 50%;
    background: #ffffff;
    transition: transform 160ms ease;
  }
  .switch input:checked + .slider { background: var(--accent); }
  .switch input:checked + .slider:before { transform: translateX(16px); }

  .calib-item {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    padding: 11px 13px;
    border-radius: 8px;
    border: 1px solid var(--border-subtle);
    background: var(--bg);
    cursor: pointer;
    transition: border-color 140ms ease, background 140ms ease;
  }
  .calib-item:hover { background: var(--surface-hover); }
  .calib-item.checked { border-color: var(--accent); background: var(--accent-soft); }
  .calib-time {
    display: inline-block;
    padding: 1px 7px;
    border-radius: 10px;
    background: rgba(56, 139, 253, 0.16);
    color: #58a6ff;
    font-size: 11px;
    font-weight: 600;
  }
  .calib-check {
    width: 18px;
    height: 18px;
    accent-color: var(--accent);
    margin-top: 2px;
    cursor: pointer;
    flex-shrink: 0;
  }

  .plate-cards {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
  }
  .plate-card {
    position: relative;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
    padding: 14px 10px;
    border-radius: 10px;
    border: 1.5px solid var(--border);
    background: var(--bg);
    color: var(--fg);
    cursor: pointer;
    text-align: center;
    transition: border-color 140ms ease, background 140ms ease;
  }
  .plate-card:hover { background: var(--surface-hover); }
  .plate-card.selected { border-color: var(--accent); background: var(--accent-soft); }
  .plate-visual {
    width: 96px;
    height: 96px;
    border-radius: 6px;
    border: 1px solid var(--border);
    position: relative;
  }
  .plate-visual.textured { background: radial-gradient(circle at 30% 30%, #3a342c, #25221e); }
  .plate-visual.cool     { background: linear-gradient(135deg, #567da8, #456a94); }
  .plate-visual.smooth   { background: linear-gradient(135deg, #403e3c, #2b2928); }
  .plate-name { font-size: 12px; font-weight: 600; line-height: 1.3; }

  .nozzle-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 8px;
  }
  .nozzle-card {
    position: relative;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 6px;
    padding: 10px 6px;
    border-radius: 9px;
    border: 1.5px solid var(--border);
    background: var(--bg);
    color: var(--fg);
    cursor: pointer;
    text-align: center;
  }
  .nozzle-card:hover { background: var(--surface-hover); }
  .nozzle-card.selected { border-color: var(--accent); background: var(--accent-soft); }
  .nozzle-card .nz-size { font-size: 12.5px; font-weight: 700; }
  .nozzle-card .nz-mat  { font-size: 11px; color: var(--fg-secondary); }

  .check-badge {
    position: absolute;
    top: 7px;
    right: 7px;
    width: 18px;
    height: 18px;
    border-radius: 50%;
    background: var(--accent);
    color: #ffffff;
    font-size: 11px;
    font-weight: 700;
    display: none;
    align-items: center;
    justify-content: center;
  }
  .plate-card.selected .check-badge,
  .nozzle-card.selected .check-badge { display: flex; }

  /* ---- Native Studio Modal (Filament Editor, Assist, AI, Calib, Plate, Nozzle, MQTT) ---- */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.58);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 1000;
    padding: 16px;
  }
  .modal-backdrop.open { display: flex; }

  .modal-card {
    width: 100%;
    max-width: 380px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.45);
    overflow: hidden;
  }
  .modal-card.wide { max-width: 680px; }

  .files-toolbar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; flex-wrap: wrap;
  }
  .files-search {
    width: 100%; padding: 7px 10px; border-radius: 6px;
    border: 1px solid var(--border); background: var(--bg); color: var(--fg);
    font-size: 12px; outline: none;
  }
  .files-search:focus { border-color: var(--accent); }
  .files-list {
    max-height: 310px; overflow-y: auto;
    display: flex; flex-direction: column; gap: 6px;
    padding-right: 2px;
  }
  .file-row {
    display: flex; align-items: center; gap: 10px;
    padding: 8px 10px; border-radius: 6px;
    background: var(--bg); border: 1px solid var(--border-subtle);
  }
  .file-row:hover { border-color: var(--border); }
  .file-thumb {
    width: 54px; height: 54px; border-radius: 6px; flex-shrink: 0;
    background: var(--surface-2); border: 1px solid var(--border-subtle);
    display: flex; align-items: center; justify-content: center;
    overflow: hidden; color: var(--fg-muted); padding: 2px;
  }
  .file-thumb img { width: 100%; height: 100%; object-fit: contain; display: block; border-radius: 4px; }
  .file-info { flex: 1; min-width: 0; }
  .file-name {
    font-size: 12.5px; font-weight: 600; color: var(--fg);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .file-sub {
    font-size: 11px; color: var(--fg-muted); margin-top: 2px;
    display: flex; gap: 8px; flex-wrap: wrap;
  }
  .file-actions { display: flex; gap: 6px; flex-shrink: 0; }
  .files-opts {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
    padding: 8px 10px; border-radius: 6px;
    background: var(--bg); border: 1px solid var(--border-subtle);
    font-size: 11.5px; color: var(--fg-muted);
  }
  .files-opts label {
    display: inline-flex; align-items: center; gap: 5px; cursor: pointer; color: var(--fg);
  }
  .files-opts input { accent-color: var(--accent); margin: 0; cursor: pointer; }
  .files-confirm {
    display: none; padding: 9px 12px; border-radius: 6px;
    background: var(--accent-soft); border: 1px solid rgba(0,150,136,0.45);
    align-items: center; justify-content: space-between; gap: 10px;
  }
  .files-confirm.danger {
    background: rgba(229,115,115,0.14); border-color: rgba(229,115,115,0.45);
  }
  .files-confirm.open { display: flex; }
  .files-empty {
    padding: 26px 12px; text-align: center; color: var(--fg-muted); font-size: 12px;
  }

  .modal-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 12px 16px;
    border-bottom: 1px solid var(--border-subtle);
    background: var(--sidebar);
  }
  .modal-head h3 {
    margin: 0;
    font-size: 13.5px;
    font-weight: 600;
    color: var(--fg);
  }

  .modal-body {
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .modal-preview-row {
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 10px 12px;
    background: var(--bg);
    border: 1px solid var(--border-subtle);
    border-radius: 6px;
  }

  .modal-field {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .modal-field label {
    font-size: 11.5px;
    font-weight: 600;
    color: var(--fg-secondary);
  }

  .modal-foot {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
    padding: 10px 16px;
    border-top: 1px solid var(--border-subtle);
    background: var(--sidebar);
  }

  /* ---- Badges & Buttons ---- */
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 4px 9px;
    border-radius: 4px;
    font-size: 12px;
    font-weight: 600;
    line-height: 1.2;
    white-space: nowrap;
  }
  .badge.ok { background: var(--accent-soft); color: var(--accent-text); }
  .badge.off { background: var(--surface-hover); color: var(--fg-secondary); }
  .badge.warn { background: var(--warn-soft); color: var(--warn-text); }
  .badge.err { background: var(--danger-soft); color: var(--danger-text); }

  button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    padding: 5px 11px;
    border-radius: 5px;
    border: 1px solid var(--border);
    background: var(--surface-hover);
    color: var(--fg);
    font-family: inherit;
    font-size: 12px;
    font-weight: 550;
    line-height: 1.25;
    cursor: pointer;
    transition: background 140ms ease, border-color 140ms ease, color 140ms ease;
    white-space: nowrap;
  }
  button:hover:not(:disabled) {
    background: var(--surface-active);
    border-color: var(--fg-muted);
  }
  button:focus-visible, input:focus-visible, summary:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  button.primary {
    background: var(--accent);
    border-color: var(--accent);
    color: var(--accent-fg);
  }
  button.primary:hover:not(:disabled) {
    background: var(--accent-hover);
    border-color: var(--accent-hover);
  }
  button.danger {
    background: var(--danger-soft);
    border-color: var(--danger-border);
    color: var(--danger-text);
  }
  button.danger:hover:not(:disabled) {
    background: var(--danger);
    border-color: var(--danger);
    color: #ffffff;
  }
  button.danger-solid {
    background: var(--danger);
    border-color: var(--danger);
    color: #ffffff;
  }
  button.danger-solid:hover:not(:disabled) {
    background: var(--danger-hover);
    border-color: var(--danger-hover);
  }
  button.ghost {
    background: var(--surface-hover);
    border-color: var(--border);
    color: var(--fg);
  }
  button.ghost:hover:not(:disabled) {
    background: var(--surface-active);
    border-color: var(--fg-muted);
    color: var(--fg);
  }
  button.btn-sm { padding: 4px 9px; font-size: 12px; }
  button:disabled { opacity: 0.4; cursor: not-allowed; }

  .confirm {
    margin-top: 10px;
    padding: 10px 12px;
    border: 1px solid var(--warn-border);
    border-radius: 5px;
    background: var(--warn-soft);
    color: var(--fg);
    font-size: 12.5px;
  }
  .confirm.stop { border-color: var(--danger-border); background: var(--danger-soft); }

  #camError, #bridgeError {
    margin-top: 8px;
    padding: 8px 10px;
    border-radius: 5px;
    font-size: 12px;
    background: var(--danger-soft);
    border: 1px solid var(--danger-border);
    color: var(--danger-text);
    display: none;
  }

  #uploadBox {
    margin: 10px 20px 0;
    padding: 10px 12px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 6px;
  }

  details.diag {
    padding: 10px 20px 14px;
    border-top: 1px solid var(--border-subtle);
    background: var(--bg);
  }
  details.diag summary {
    cursor: pointer;
    font-size: 12px;
    color: var(--fg-muted);
    list-style: none;
  }
  details.diag summary::-webkit-details-marker { display: none; }
  details.diag summary:hover { color: var(--fg-secondary); }
  pre {
    margin: 8px 0 0;
    font-family: "Cascadia Mono", "Consolas", ui-monospace, monospace;
    font-size: 12px;
    max-height: 180px;
    overflow: auto;
    background: var(--input-bg);
    border: 1px solid var(--border-subtle);
    color: var(--fg-secondary);
    padding: 10px;
    border-radius: 5px;
  }

  /* ==========================================================================
     Refinement layer: one radius / type / spacing scale, quieter chrome,
     anchored right panel, flat device list, drawn icons, responsive rail.
     ========================================================================== */
  :root {
    --r-sm: 6px;
    --r-md: 8px;
    --r-lg: 12px;
    --ease-out: cubic-bezier(0.16, 1, 0.3, 1);
  }

  /* ---- Shell & rhythm ---- */
  .shell { grid-template-columns: 236px minmax(0, 1fr); }
  .workspace-grid { grid-template-columns: minmax(0, 1fr) 404px; }
  .col-left { border-right: 1px solid var(--border-subtle); }
  .zone { padding: 14px 18px; }
  .zone-cam { padding: 14px 18px 12px; }
  .zone-sep { border-bottom: 1px solid var(--border-subtle); }
  .col-right > .zone:last-child { flex: 1 1 auto; border-bottom: 0; }
  .left-bottom { border-top: 1px solid var(--border-subtle); min-height: 248px; }
  .rail-section:has(+ .rail-footer) { border-bottom: 0; }
  .zone-div { border-right: 1px solid var(--border-subtle); }
  .pane-head { margin-bottom: 10px; min-height: 28px; }
  .pane-title { font-size: 13px; font-weight: 600; letter-spacing: 0; }

  /* ---- Left rail ---- */
  .rail { border-right: 1px solid var(--border-subtle); }
  .rail-section { padding: 14px 16px; border-bottom: 1px solid var(--border-subtle); }
  .rail-title { font-size: 12px; font-weight: 600; color: var(--fg-secondary); }
  .printer-thumb { width: 52px; height: 52px; }
  h1#printerName { font-size: 14px; font-weight: 650; }
  .kv-row { padding: 6px 0; }
  .kv-row:last-child { padding-bottom: 0; }

  .dev-cards { gap: 2px; margin-top: 10px; }
  .dev-card {
    width: calc(100% + 16px);
    margin: 0 -8px;
    padding: 7px 8px;
    border: 0;
    border-radius: var(--r-sm);
    background: transparent;
  }
  .dev-card:hover { background: var(--surface-hover); border-color: transparent; }
  .dev-card-lbl { font-size: 11px; }
  .dev-card-val { font-size: 12.5px; }
  .dev-card-chev { display: inline-flex; align-items: center; color: var(--fg-muted); transition: color 140ms var(--ease-out); }
  .dev-card:hover .dev-card-chev { color: var(--accent-text); }

  .rail-footer { padding: 12px 16px 14px; gap: 6px; border-top: 1px solid var(--border-subtle); min-height: 248px; justify-content: space-between; }
  .rail-footer .row-between { min-height: 28px; flex-wrap: nowrap; gap: 6px; }
  .rail-footer .row-between > .muted { font-size: 12px; white-space: nowrap; }
  .rail-footer .row-between > button,
  .rail-footer .row-between > select { min-width: 84px; justify-content: center; }
  .rail-footer button.ghost { border-color: var(--border); color: var(--fg); }
  .rail-footer button.ghost:hover:not(:disabled) { border-color: var(--fg-muted); }
  .account-line { font-size: 11.5px; }

  /* ---- Buttons: one vocabulary, quiet by default ---- */
  button {
    padding: 5px 12px;
    border-radius: var(--r-sm);
    background: transparent;
    border-color: var(--border);
    transition: background 140ms var(--ease-out), border-color 140ms var(--ease-out), color 140ms var(--ease-out);
  }
  button:hover:not(:disabled) { background: var(--surface-hover); border-color: var(--fg-muted); }
  button.btn-sm { padding: 4px 10px; font-size: 12px; }
  button.ghost { background: transparent; border-color: var(--border-subtle); color: var(--fg-secondary); }
  button.ghost:hover:not(:disabled) { background: var(--surface-hover); border-color: var(--border); color: var(--fg); }
  button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-fg); }
  button.primary:hover:not(:disabled) { background: var(--accent-hover); border-color: var(--accent-hover); }
  button.danger { background: transparent; border-color: var(--danger-border); color: var(--danger-text); }
  button.danger:hover:not(:disabled) { background: var(--danger); border-color: var(--danger); color: #ffffff; }
  button.danger-solid { background: var(--danger); border-color: var(--danger); color: #ffffff; }
  button svg { flex-shrink: 0; }

  /* ---- Segmented controls ---- */
  .seg-group, .plate-seg {
    padding: 2px;
    gap: 2px;
    border: 0;
    border-radius: var(--r-md);
    background: var(--bg);
    overflow: visible;
  }
  .seg-group button, .plate-seg button {
    border: 0;
    border-radius: var(--r-sm);
    padding: 4px 11px;
    font-size: 12px;
    background: transparent;
    color: var(--fg-secondary);
  }
  .seg-group button:hover:not(:disabled), .plate-seg button:hover:not(:disabled) { background: var(--surface-hover); color: var(--fg); }
  .seg-group button.active, .plate-seg button.active,
  .seg-group button.active:hover:not(:disabled), .plate-seg button.active:hover:not(:disabled) {
    background: var(--accent);
    color: var(--accent-fg);
  }

  /* ---- Fields ---- */
  input[type="number"], select, .field-input {
    min-height: 28px;
    padding: 4px 8px;
    border-radius: var(--r-sm);
    border: 1px solid var(--border);
    background: var(--input-bg);
    color: var(--fg);
    font-family: inherit;
    font-size: 12px;
  }
  .field-input {
    flex: 1;
    min-width: 180px;
    padding: 6px 9px;
    font-family: "Cascadia Mono", "Consolas", ui-monospace, monospace;
    font-size: 11.5px;
  }
  input[type="number"] { width: 64px; }
  input[type="number"]:focus-visible, select:focus-visible, .field-input:focus-visible {
    outline: none;
    border-color: var(--accent);
    box-shadow: 0 0 0 3px var(--accent-soft);
  }
  .temp-set-row input[type="number"] { flex: 1; width: auto; min-width: 0; }
  .rail-footer select, select#langSelect {
    background-color: var(--input-bg);
    color: var(--fg);
    border-color: var(--border);
    cursor: pointer;
  }
  [data-theme="light"] .rail-footer select,
  [data-theme="light"] select#langSelect {
    background-color: var(--surface);
    color: var(--fg);
  }
  [data-theme="light"] button:disabled { opacity: 0.56; }

  /* ---- Badges ---- */
  .badge { padding: 3px 9px; border-radius: 999px; font-size: 11.5px; }

  /* ---- Camera ---- */
  .cam-wrap { border-radius: var(--r-md); border-color: var(--border-subtle); }
  .cam-foot { margin-top: 8px; }

  /* ---- Print task ---- */
  .job-hero { gap: 14px; margin-bottom: 12px; }
  .job-thumb-box { width: 64px; height: 64px; border-radius: var(--r-md); border-color: var(--border-subtle); }
  #jobThumb { width: 58px; height: 58px; }
  .job-pct { font-size: 22px; font-weight: 600; }
  .bar { height: 4px; border-radius: 2px; background: var(--border-subtle); }
  .job-stats { gap: 10px; padding: 10px 0; border-top: 0; border-bottom: 1px solid var(--border-subtle); }
  .job-controls { margin-top: 12px; gap: 6px; }
  .zone:has(#printStateBadge.off) .job-stats .stat-v { color: var(--fg-muted); font-weight: 500; }

  /* ---- Print control: temperatures lead, actions anchor to the bottom ---- */
  .thermals { gap: 0; padding-bottom: 14px; }
  .thermal-unit { padding-right: 14px; }
  .thermal-unit + .thermal-unit { padding-right: 0; padding-left: 14px; border-left: 1px solid var(--border-subtle); }
  .thermal-val { font-size: 26px; font-weight: 600; letter-spacing: -0.025em; margin: 4px 0 8px; }
  .thermal-val small { font-size: 13px; }
  .thermal-track { height: 4px; border-radius: 2px; background: var(--border-subtle); margin-bottom: 10px; }
  .ctrl-row { padding: 9px 0; }
  .fan-custom-row { margin-top: 8px; }
  .ctrl-actions {
    margin-top: auto;
    padding-top: 14px;
    border-top: 1px solid var(--border-subtle);
    gap: 6px;
  }
  .ctrl-nav-btn { padding: 8px 9px; gap: 4px; border-radius: var(--r-md); background: transparent; font-size: 12px; }
  .ctrl-nav-btn:hover:not(:disabled) { background: var(--surface-hover); }
  .ctrl-nav-btn span.chev { display: inline-flex; align-items: center; color: var(--fg-muted); }
  #calibHint { margin-top: 10px; }

  /* ---- Materials & motion ---- */
  .spool-slot { border-radius: var(--r-md); padding: 8px 4px 6px; gap: 4px; }
  .spool-slot.active-feed { border-color: var(--ok); box-shadow: inset 0 0 0 1px var(--ok); }
  .extruder-col { border-left: 1px solid var(--border-subtle); }
  .round-icon-btn, .dpad-ring, .z-pill, .extruder-btn { border-color: var(--border); }
  .dpad-btn { gap: 3px; }
  .dpad-btn svg, .z-pill button svg { width: 12px; height: 12px; }
  .z-pill button { gap: 2px; }

  /* ---- Modals ---- */
  .modal-card { border-radius: var(--r-lg); border-color: var(--border); box-shadow: 0 24px 64px rgba(0, 0, 0, 0.5); }
  .modal-head { padding: 14px 18px; background: var(--surface); }
  .modal-head h3 { font-size: 14px; }
  .modal-body { padding: 16px 18px; }
  .modal-foot { padding: 12px 18px; background: var(--surface); }
  .toggle-row, .calib-item { border-radius: var(--r-md); }
  .calib-time { background: var(--accent-soft); color: var(--accent-text); }
  #picker, #signinBlock { border-radius: var(--r-md); }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { transition-duration: 0.01ms !important; animation-duration: 0.01ms !important; }
  }

  /* ---- Responsive: keep two columns as long as possible, then stack ---- */
  @media (max-width: 1279px) {
    .shell { grid-template-columns: 212px minmax(0, 1fr); }
    .workspace-grid { grid-template-columns: minmax(0, 1fr) 368px; }
    .ctrl-nav-btn { padding: 7px 7px; font-size: 11.5px; }
    .col-left { overflow-y: auto; }
    .zone-cam { flex: 1 0 auto; }
    .cam-wrap { flex: none; min-height: 0; aspect-ratio: 16 / 9; }
    .left-bottom { grid-template-columns: 1fr; }
    .zone-div { border-right: 0; border-bottom: 1px solid var(--border-subtle); }
  }
  @media (max-width: 899px) {
    .shell { grid-template-columns: 1fr; height: auto; overflow: visible; }
    .main { height: auto; overflow: visible; }
    .rail { border-right: 0; border-bottom: 1px solid var(--border-subtle); }
    .workspace-grid { grid-template-columns: 1fr; overflow: visible; }
    .col-left { border-right: 0; border-bottom: 1px solid var(--border-subtle); overflow: visible; }
    .col-right { overflow: visible; }
  }
  .rail, .rail-section, .rail-footer, .col-left,
  .left-bottom, .zone-div, .zone-sep { border: 0; }
</style>
</head>
<body>

<div class="shell">
  <!-- LEFT STUDIO RAIL -->
  <aside class="rail">
    <div class="rail-section">
      <div class="rail-head">
        <h2 class="rail-title">Impressora</h2>
        <div class="row" style="gap:4px;">
          <button id="btnForceRefresh" type="button" class="btn-sm ghost" title="Atualizar status, filamentos e trabalho da nuvem agora" aria-label="Atualizar dados da impressora">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
          </button>
          <button id="btnSelect" type="button" class="btn-sm ghost">Trocar</button>
        </div>
      </div>
      <div class="printer-item">
        <img class="printer-thumb" src="data:image/png;base64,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" alt="Anycubic Kobra X">
        <div class="printer-meta">
          <h1 id="printerName">Anycubic Kobra X</h1>
          <div class="printer-sub">
            <span id="liveDot" class="status-dot" aria-hidden="true"></span>
            <span id="conn" class="badge off">Offline</span>
          </div>
        </div>
      </div>
    </div>

    <div class="rail-section">
      <div class="rail-head">
        <h2 class="rail-title">Info do dispositivo</h2>
      </div>
      <div class="kv-list">
        <div class="kv-row">
          <span class="kv-k">Modelo</span>
          <span class="kv-v" id="printerModel">Anycubic Kobra X</span>
        </div>
        <div class="kv-row">
          <span class="kv-k">Firmware</span>
          <span class="kv-v mono" id="devFirmware">-</span>
        </div>
        <div class="kv-row">
          <span class="kv-k">CN</span>
          <span class="kv-v mono" id="devCn" title="">-</span>
        </div>
        <div class="kv-row">
          <span class="kv-k">Uso total</span>
          <span class="kv-v num" id="devUsage">-</span>
        </div>
        <div class="kv-row">
          <span class="kv-k">Sinal</span>
          <span class="kv-v num" id="lastMsg">-</span>
        </div>
      </div>

      <div class="dev-cards">
        <button id="btnOpenPlate" type="button" class="dev-card" title="Configurações da mesa aquecida / placa">
          <span class="dev-card-meta">
            <span class="dev-card-lbl">Placa de impressão</span>
            <span class="dev-card-val" id="devBedType">PEI Texturizada</span>
          </span>
          <span class="dev-card-chev"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
        </button>
        <button id="btnOpenNozzle" type="button" class="dev-card" title="Configurações do bico">
          <span class="dev-card-meta">
            <span class="dev-card-lbl">Bocal</span>
            <span class="dev-card-val" id="devNozzle">0.4mm Aço end.</span>
          </span>
          <span class="dev-card-chev"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
        </button>
        <button id="btnOpenFiles" type="button" class="dev-card" title="Ver e imprimir arquivos salvos na impressora, USB ou Nuvem">
          <span class="dev-card-meta">
            <span class="dev-card-lbl">Arquivos salvos</span>
            <span class="dev-card-val" id="devFilesSummary">Impressora · USB · Nuvem</span>
          </span>
          <span class="dev-card-chev"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
        </button>
      </div>
    </div>

    <div class="rail-footer">
      <div class="bridge-mini">
        <span id="bridgeBadge" class="badge off">Ponte...</span>
        <button id="btnBridgeCopy" type="button" class="btn-sm ghost" title="Copiar API Key da ponte local 127.0.0.1:5766">Copiar API</button>
        <span id="bridgeHost" class="sr-hidden">127.0.0.1:5766</span>
        <span id="bridgePort" class="sr-hidden">5766</span>
        <span id="bridgeKey" class="sr-hidden">-</span>
        <span id="bridgeLast" class="sr-hidden"></span>
      </div>
      <div id="bridgeError"></div>
      <div class="account-line" id="loginState">Verificando conta...</div>
      <div class="row-between">
        <span class="muted">Tema</span>
        <button id="btnTheme" type="button" class="btn-sm">
          <svg id="themeIcon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>
          <span id="themeLabel">Claro</span>
        </button>
      </div>
      <div class="row-between">
        <span class="muted">Idioma</span>
        <select id="langSelect" class="btn-sm ghost" title="Selecionar idioma" aria-label="Idioma"><option value="pt">PT-BR</option><option value="en">English</option><option value="es">Español</option><option value="de">Deutsch</option><option value="fr">Français</option><option value="it">Italiano</option><option value="zh">中文</option><option value="ru">Русский</option><option value="ja">日本語</option></select>
      </div>
      <div class="row-between">
        <span class="muted">Nuvem (2 GB)</span>
        <button id="btnSaveCloud" type="button" class="btn-sm ghost" title="Define se os G-codes enviados ficam salvos na nuvem Anycubic (2 GB) ou se são apagados após uso">Não salvar</button>
      </div>
      <div class="row-between">
        <span class="muted">Diagnóstico</span>
        <button id="btnOpenDiag" type="button" class="btn-sm ghost">MQTT</button>
      </div>
      <div class="row-between">
        <span class="muted" id="pluginVersionLabel">Workbench v1.3.9</span>
        <button id="btnCheckUpdate" type="button" class="btn-sm ghost" title="Verificar atualizações do plugin no GitHub">Atualizar</button>
      </div>
    </div>
  </aside>

  <!-- MAIN WORKSPACE -->
  <main class="main">
    <div class="banner-zone">
      <div id="notice" role="status" aria-live="polite"></div>
      <div id="updateBar" style="display:none; margin-top:8px; padding:8px 12px; border-radius:6px; background:rgba(34,197,94,0.14); border:1px solid rgba(34,197,94,0.45); align-items:center; justify-content:space-between; gap:10px;">
        <div style="font-size:12px; color:var(--fg); overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
          <strong id="updateBarTitle">Plugin atualizado!</strong> <span id="updateBarMsg">Reinicie o OrcaSlicer para ativar a nova versão.</span>
        </div>
        <div style="display:flex; gap:6px; flex-shrink:0;">
          <button id="btnDismissUpdate" type="button" class="btn-sm ghost">OK</button>
        </div>
      </div>
      <div id="pendingPrintBar" style="display:none; margin-top:8px; padding:8px 12px; border-radius:6px; background:var(--accent-soft); border:1px solid rgba(0,150,136,0.4); align-items:center; justify-content:space-between; gap:10px;">
        <div style="font-size:12px; color:var(--fg); overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
          <strong>Pronto para imprimir:</strong> <span id="pendingPrintName">-</span>
        </div>
        <div style="display:flex; gap:6px; flex-shrink:0;">
          <button id="btnOpenPendingPrint" type="button" class="btn-sm primary">Iniciar impressão</button>
          <button id="btnCancelPendingPrint" type="button" class="btn-sm ghost">Cancelar</button>
        </div>
      </div>
      <div class="muted" id="autoNote" style="display:none; margin-top:10px;">
        O monitoramento inicia automaticamente com a impressora selecionada.
      </div>
    </div>

    <section id="picker">
      <div class="row-between" style="margin-bottom:6px;">
        <strong style="font-size:13px;">Selecionar impressora da conta</strong>
        <button id="pickerClose" type="button" class="btn-sm ghost">Fechar</button>
      </div>
      <div id="pickerList"></div>
    </section>

    <section id="signinBlock">
      <div class="row-between" style="gap:8px; flex-wrap:wrap;">
        <strong id="signinTitle" style="font-size:13px;">Conectar conta Anycubic Cloud</strong>
        <button id="btnAutoDetectLogin" type="button" class="btn-sm primary">Detectar automaticamente (Anycubic Slicer Next)</button>
      </div>
      <div id="signinSteps" class="secondary" style="margin-top:6px; line-height:1.45;">
        1. Abra o <b>Anycubic Slicer Next</b> e faça login na sua conta Anycubic.<br>
        2. Clique em <b>Detectar automaticamente</b> acima, ou cole abaixo o seu token RS256 (começa com <code>eyJ...</code>):
      </div>
      <div class="row" style="margin-top:8px; gap:6px;">
        <input id="quickTokenInput" type="text" spellcheck="false"
               placeholder="Cole o token RS256 (eyJ...) ou linha do log aqui..." class="field-input">
        <button id="btnQuickLogin" type="button" class="btn-sm primary">Entrar</button>
      </div>
      <details style="margin-top:8px; font-size:11.5px; color:var(--fg-muted);">
        <summary id="signinManualSummary" style="cursor:pointer;">Como encontrar o token manualmente (Windows / macOS / Linux)?</summary>
        <div id="signinManualBody" style="margin-top:6px; line-height:1.5;">
          <b>Windows:</b> procure por <code>eyJhbGciOiJSUzI1NiIs</code> nos logs em <code>%APPDATA%\\AnycubicSlicerNext\\log\\</code> (arquivos <code>.log</code> ou <code>.log.0</code>).<br>
          <b>macOS (v2.0.0.7+):</b> abra o Terminal após logar no Anycubic Slicer Next e execute:<br>
          <code style="display:block; margin:4px 0; padding:5px 7px; background:var(--surface-2); border-radius:5px; user-select:all; word-break:break-all;">grep -rhoE 'eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+' ~/Library/Application\\ Support/AnycubicSlicerNext/log/ | tail -n 1 | pbcopy</code>
          Depois é só colar (Cmd+V) no campo acima e clicar em <b>Entrar</b>.
        </div>
      </details>
    </section>

    <div id="uploadBox" style="display:none;">
      <div class="row-between" style="margin-bottom:6px;">
        <span class="secondary" id="uploadPhase">Enviando...</span>
        <span class="secondary num" id="uploadPct">0%</span>
      </div>
      <div class="bar"><div id="uploadBar"></div></div>
    </div>

    <!-- 2-COLUMN ZERO-SCROLL WORKSPACE -->
    <div class="workspace-grid">
      <!-- LEFT COLUMN: CAMERA + (FILAMENTS | MOTION) -->
      <div class="col-left">
        <section class="zone zone-cam">
          <div class="pane-head">
            <div class="row">
              <h2 class="pane-title">Câmera</h2>
              <span id="camBadge" class="badge off">Desligada</span>
              <span class="muted num" id="camStats"></span>
            </div>
            <div class="row">
              <button id="btnLight" type="button" class="btn-sm ghost" title="Ligar/Desligar luz da câmera">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V17h8v-2.3A7 7 0 0 0 12 2z"/></svg>
                <span id="lightLabel">Luz</span>
              </button>
              <button id="btnCamStart" type="button" class="btn-sm primary">Iniciar</button>
              <button id="btnCamReconnect" type="button" class="btn-sm">Reconectar</button>
              <button id="btnCamStop" type="button" class="btn-sm ghost">Parar</button>
              <button id="btnCamFs" type="button" class="btn-sm ghost" title="Tela cheia" aria-label="Expandir câmera em tela cheia">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>
              </button>
            </div>
          </div>

          <div id="camStage" class="cam-wrap">
            <video id="camVideo" autoplay muted playsinline></video>
            <div id="camPlaceholder" class="cam-placeholder">
              <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M23 7l-7 5 7 5V7z"/><rect x="1" y="5" width="15" height="14" rx="2"/></svg>
              <span>Câmera desligada. Clique em <b>Iniciar</b> para abrir o vídeo ao vivo.</span>
            </div>
          </div>

          <div class="cam-foot">
            <span class="muted" id="camHint">Visualização via nuvem sem interferir na impressão ativa.</span>
          </div>
          <div id="camError"></div>
        </section>

        <div class="left-bottom">
          <!-- Gestão de Filamentos (4 Slots Kobra X — Modal Edit) -->
          <section class="zone zone-div">
            <div class="pane-head">
              <h2 class="pane-title">Gestão de materiais</h2>
              <span class="muted" id="activeSlotLabel">4 canais</span>
            </div>

            <div id="spoolsGrid" class="spools-grid"></div>
            <div id="aceDryInfo" class="muted" style="display:none; font-size:11px; padding:0 0 6px;"></div>

            <div class="extruder-bar">
              <span class="muted" style="font-size:11px;">Clique no filamento para selecionar</span>
              <button id="btnEditSlot" type="button" class="btn-sm primary" title="Editar cor e material do filamento selecionado">Editar</button>
            </div>
          </section>

          <!-- Mover Eixo (D-pad circular) + Extrusor -->
          <section class="zone">
            <div class="pane-head">
              <h2 class="pane-title">Mover eixo</h2>
              <div class="seg-group" id="stepGroup">
                <button type="button" data-step="1">1mm</button>
                <button type="button" data-step="15" class="active">15mm</button>
                <button type="button" data-step="50">50mm</button>
              </div>
            </div>

            <div class="motion-wrap">
              <div class="motion-left">
                <div class="side-home-col">
                  <button type="button" class="round-icon-btn" data-axis="5" data-dir="2" title="Home todos os eixos (X, Y e Z)" aria-label="Home todos os eixos (X, Y e Z)">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 10.5L12 3l9 7.5"/><path d="M5 10v10h14V10"/><path d="M9 20v-6h6v6"/></svg>
                  </button>
                  <button id="btnUnlockMotors" type="button" class="round-icon-btn" title="Movimento manual (Destravar motores)" aria-label="Movimento manual">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 11V6a2 2 0 0 0-4 0v4"/><path d="M14 10V4a2 2 0 0 0-4 0v6"/><path d="M10 10.5V6a2 2 0 0 0-4 0v8"/><path d="M6 14a6 6 0 0 0 12 0v-3"/><path d="M18 3l2 2-2 2"/></svg>
                  </button>
                </div>

                <div class="dpad-ring" aria-label="Controle X e Y">
                  <button type="button" class="dpad-btn dpad-up" data-axis="2" data-dir="1" title="Mover Y+"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 15 12 9 18 15"/></svg><span>Y</span></button>
                  <button type="button" class="dpad-btn dpad-down" data-axis="2" data-dir="0" title="Mover Y-"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg><span>Y</span></button>
                  <button type="button" class="dpad-btn dpad-left" data-axis="1" data-dir="0" title="Mover X-"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 6 9 12 15 18"/></svg><span>X</span></button>
                  <button type="button" class="dpad-btn dpad-right" data-axis="1" data-dir="1" title="Mover X+"><span>X</span><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 6 15 12 9 18"/></svg></button>
                  <button type="button" class="dpad-center" data-axis="4" data-dir="2" title="Home X e Y" aria-label="Home X e Y">
                    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 10.5L12 3l9 7.5"/><path d="M5 10v10h14V10"/><path d="M9 20v-6h6v6"/></svg>
                  </button>
                </div>

                <div class="z-pill" aria-label="Controle eixo Z">
                  <button type="button" data-axis="3" data-dir="1" title="Subir Z"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 15 12 9 18 15"/></svg><span>Z</span></button>
                  <button type="button" class="z-home" data-axis="3" data-dir="2" title="Home Z" aria-label="Home Z">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 10.5L12 3l9 7.5"/><path d="M5 10v10h14V10"/></svg>
                  </button>
                  <button type="button" data-axis="3" data-dir="0" title="Descer Z"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg><span>Z</span></button>
                </div>
              </div>

              <div class="extruder-col">
                <span class="extruder-title">Extrusor</span>
                <button id="btnRetract" type="button" class="extruder-btn" title="Recuar filamento da extrusora" aria-label="Recuar filamento">
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 7v7a4 4 0 0 0 8 0V5"/><polyline points="13 9 17 5 21 9"/></svg>
                </button>
                <div class="extruder-head" title="Cabeçote da extrusora">
                  <svg width="30" height="44" viewBox="0 0 36 52" aria-hidden="true">
                    <rect x="13" y="2" width="10" height="5" rx="1.5" fill="var(--fg-muted)"/>
                    <rect x="4" y="7" width="28" height="36" rx="5" fill="var(--surface-active)" stroke="var(--border)" stroke-width="1.5"/>
                    <rect x="9" y="13" width="18" height="20" rx="3" fill="#121214"/>
                    <text id="extruderSlotNum" x="18" y="27" text-anchor="middle" fill="#ededef" font-size="11" font-weight="700" font-family="Segoe UI, sans-serif">1</text>
                    <polygon points="13,43 23,43 18,50" fill="var(--fg-muted)"/>
                  </svg>
                </div>
                <button id="btnFeed" type="button" class="extruder-btn" title="Carregar / Extrudar canal selecionado" aria-label="Carregar filamento">
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 6h3a4 4 0 0 1 4 4v9"/><polyline points="11 15 15 19 19 15"/></svg>
                </button>
              </div>
            </div>

            <div class="row-between" style="margin-top:6px;">
              <span class="muted" id="motionHint" style="font-size:11px;">Disponível quando parada</span>
            </div>
          </section>
        </div>
      </div>

      <!-- RIGHT COLUMN: ACTIVE PRINT + PRINT CONTROLS + PLATE & CALIBRATION -->
      <div class="col-right">
        <!-- Tarefa de impressão -->
        <section class="zone zone-sep">
          <div class="pane-head">
            <h2 class="pane-title">Tarefa de impressão</h2>
            <span id="printStateBadge" class="badge off"><span id="printState">Ociosa</span></span>
          </div>

          <div class="job-hero">
            <div class="job-thumb-box">
              <img id="jobThumb" src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7" alt="Prévia 3D da peça em impressão">
              <div id="jobThumbEmpty" class="job-thumb-empty">
                <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3z"/><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5"/></svg>
              </div>
            </div>
            <div class="job-main">
              <div id="file" class="job-file" title="">Nenhuma impressão ativa</div>
              <div id="jobSubMeta" class="job-submeta">Aguardando trabalho</div>
              <div class="job-pct-row">
                <span class="muted" id="jobHint">Controles disponíveis durante impressão.</span>
                <span class="job-pct num"><span id="progress">0</span>%</span>
              </div>
              <div class="bar"><div id="bar"></div></div>
            </div>
          </div>

          <div id="stageTrack" class="stage-track" style="display:none" aria-label="Etapas em andamento"></div>

          <div class="job-stats">
            <div>
              <div class="stat-k">Camadas</div>
              <div class="stat-v num" id="layer">-</div>
            </div>
            <div>
              <div class="stat-k">Restante</div>
              <div class="stat-v num" id="remaining">-</div>
            </div>
            <div>
              <div class="stat-k">Término</div>
              <div class="stat-v num" id="eta">-</div>
            </div>
            <div>
              <div class="stat-k">Filamento</div>
              <div class="stat-v num" id="jobWeight">-</div>
            </div>
          </div>

          <div class="job-controls">
            <button id="btnPause" type="button">Pausar</button>
            <button id="btnResume" type="button" class="primary">Retomar</button>
            <button id="btnSkipObjects" type="button">Pular peças</button>
            <button id="btnStopPrint" type="button" class="danger">Parar</button>
          </div>

          <div id="controlConfirm" class="confirm" style="display:none">
            <div id="controlConfirmText"></div>
            <div class="row" style="margin-top:8px; justify-content:flex-end;">
              <button id="controlConfirmCancel" type="button" class="btn-sm">Cancelar</button>
              <button id="controlConfirmGo" type="button" class="btn-sm danger-solid">Parar impressão</button>
            </div>
          </div>
        </section>

        <!-- Controle de impressão (abaixo da Tarefa de impressão) -->
        <section class="zone zone-sep">
          <div class="pane-head">
            <h2 class="pane-title">Controle de impressão</h2>
          </div>

          <div class="thermals">
            <div class="thermal-unit">
              <div class="thermal-top">
                <span class="thermal-label">Bocal</span>
                <span class="muted num">Alvo <span id="nozzleTarget">-</span>°C</span>
              </div>
              <div class="thermal-val num"><span id="nozzle">-</span><small>°C</small></div>
              <div class="thermal-track"><div id="nozzleGauge" class="thermal-fill nozzle"></div></div>
              <div class="temp-set-row">
                <input id="inNozzle" type="number" min="0" max="300" step="5" placeholder="°C" aria-label="Temperatura alvo do bocal">
                <button id="btnSetNozzle" type="button" class="btn-sm">Definir</button>
              </div>
            </div>

            <div class="thermal-unit">
              <div class="thermal-top">
                <span class="thermal-label">Mesa</span>
                <span class="muted num">Alvo <span id="bedTarget">-</span>°C</span>
              </div>
              <div class="thermal-val num"><span id="bed">-</span><small>°C</small></div>
              <div class="thermal-track"><div id="bedGauge" class="thermal-fill bed"></div></div>
              <div class="temp-set-row">
                <input id="inBed" type="number" min="0" max="110" step="5" placeholder="°C" aria-label="Temperatura alvo da mesa">
                <button id="btnSetBed" type="button" class="btn-sm">Definir</button>
              </div>
            </div>
          </div>

          <div class="ctrl-row">
            <span class="secondary">Modo de velocidade</span>
            <div class="seg-group" id="speedGroup">
              <button type="button" data-speed="1">Silencioso</button>
              <button type="button" data-speed="2" class="active">Padrão</button>
              <button type="button" data-speed="3">Esporte</button>
            </div>
          </div>

          <div class="ctrl-row">
            <span class="secondary">Ventoinha <span id="fanDisplay" class="muted num"></span></span>
            <div class="seg-group" id="fanGroup">
              <button type="button" data-fan="0">0%</button>
              <button type="button" data-fan="50">50%</button>
              <button type="button" data-fan="100">100%</button>
            </div>
          </div>
          <div class="fan-custom-row">
            <input id="fanSlider" type="range" min="0" max="100" step="1" value="0" title="Ajustar velocidade da ventoinha (%)" aria-label="Controle deslizante da ventoinha">
            <input id="inFan" type="number" min="0" max="100" step="5" placeholder="%" aria-label="Porcentagem da ventoinha">
            <button id="btnSetFan" type="button" class="btn-sm">Definir</button>
          </div>

          <div class="ctrl-actions">
            <button id="btnOpenAssist" type="button" class="ctrl-nav-btn" title="Assistência de impressão">
              <span class="lbl">Assistência</span><span class="chev"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
            </button>
            <button id="btnOpenAI" type="button" class="ctrl-nav-btn" title="Configurações de Detecção IA">
              <span class="lbl">Detecção IA</span><span class="chev"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
            </button>
            <button id="btnOpenCalib" type="button" class="ctrl-nav-btn" title="Calibração da impressora">
              <span class="lbl">Calibração</span><span class="chev"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
            </button>
          </div>
          <div class="muted" id="calibHint" style="margin-top:8px; font-size:11px;">
            Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.
          </div>
        </section>
      </div>
    </div>
  </main>
</div>

<!-- MODAL: ASSISTÊNCIA DE IMPRESSÃO -->
<div id="assistModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="assistModalTitle">
  <div class="modal-card wide" style="max-width:540px;">
    <div class="modal-head">
      <h3 id="assistModalTitle">Assistência de impressão</h3>
      <button id="assistModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-title">Alerta de ruptura de filamento</div>
          <div class="toggle-desc">Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.</div>
        </div>
        <label class="switch"><input id="swRunout" type="checkbox"><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-title">Alerta de entupimento de filamento</div>
          <div class="toggle-desc">Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.</div>
        </div>
        <label class="switch"><input id="swClog" type="checkbox"><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-title">Alimentação automática</div>
          <div class="toggle-desc">Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.</div>
        </div>
        <label class="switch"><input id="swAutoFeed" type="checkbox"><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-title">Detecção de correia</div>
          <div class="toggle-desc">Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.</div>
        </div>
        <label class="switch"><input id="swBelt" type="checkbox"><span class="slider"></span></label>
      </div>
    </div>
    <div class="modal-foot">
      <button id="assistModalCancel" type="button" class="btn-sm">Cancelar</button>
      <button id="btnSaveAssist" type="button" class="btn-sm primary">Salvar</button>
    </div>
  </div>
</div>

<!-- MODAL: CONFIGURAÇÕES DE DETECÇÃO IA -->
<div id="aiModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="aiModalTitle">
  <div class="modal-card" style="max-width:460px;">
    <div class="modal-head">
      <h3 id="aiModalTitle">Configurações de Detecção IA</h3>
      <button id="aiModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-title">Detecção de Espaguete</div>
          <div class="toggle-desc">Monitora falhas de extrusão via câmera durante a impressão.</div>
        </div>
        <label class="switch"><input id="swAiSpaghetti" type="checkbox"><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div class="toggle-info">
          <div class="toggle-title">Detecção de Objetos Estranhos</div>
          <div class="toggle-desc">Verifica a mesa antes de iniciar a impressão.</div>
        </div>
        <label class="switch"><input id="swAiForeign" type="checkbox"><span class="slider"></span></label>
      </div>
    </div>
    <div class="modal-foot">
      <button id="aiModalCancel" type="button" class="btn-sm">Cancelar</button>
      <button id="btnSaveAI" type="button" class="btn-sm primary">Salvar</button>
    </div>
  </div>
</div>

<!-- MODAL: CALIBRAÇÃO -->
<div id="calibModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="calibModalTitle">
  <div class="modal-card" style="max-width:470px;">
    <div class="modal-head">
      <h3 id="calibModalTitle">Calibração</h3>
      <button id="calibModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <label class="calib-item" id="rowCalibPid">
        <div class="toggle-info">
          <div class="toggle-title">PID Calibration <span class="calib-time">Tempo estimado 12min</span></div>
          <div class="toggle-desc">Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.</div>
        </div>
        <input id="chkCalibPid" type="checkbox" class="calib-check" data-mins="12">
      </label>
      <label class="calib-item" id="rowCalibRes">
        <div class="toggle-info">
          <div class="toggle-title">Resonance Compensation <span class="calib-time">Tempo estimado 2min</span></div>
          <div class="toggle-desc">Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.</div>
        </div>
        <input id="chkCalibRes" type="checkbox" class="calib-check" data-mins="2">
      </label>
      <label class="calib-item" id="rowCalibLevel">
        <div class="toggle-info">
          <div class="toggle-title">Auto Leveling <span class="calib-time">Tempo estimado 5min</span></div>
          <div class="toggle-desc">LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.</div>
        </div>
        <input id="chkCalibLevel" type="checkbox" class="calib-check" data-mins="5">
      </label>
      <label class="calib-item" id="rowCalibNoise">
        <div class="toggle-info">
          <div class="toggle-title">Active Noise Cancellation <span class="calib-time">Tempo estimado 16min</span></div>
          <div class="toggle-desc">Medição ativa de ruído dos motores para reduzir barulho durante a impressão.</div>
        </div>
        <input id="chkCalibNoise" type="checkbox" class="calib-check" data-mins="16">
      </label>
      <div style="text-align:center; margin-top:2px;">
        <div class="muted num" id="calibTotalMins" style="margin-bottom:8px;">Tempo estimado 0 minutos</div>
        <button id="btnSaveCalib" type="button" class="primary" style="width:100%; padding:8px 14px; border-radius:20px;">Aplicar calibração no próximo envio</button>
      </div>
    </div>
  </div>
</div>

<!-- MODAL: CONFIGURAÇÕES DA MESA AQUECIDA (PLACA) -->
<div id="plateModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="plateModalTitle">
  <div class="modal-card wide" style="max-width:540px;">
    <div class="modal-head">
      <h3 id="plateModalTitle">Configurações da mesa aquecida</h3>
      <button id="plateModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <div class="plate-cards" id="plateCards">
        <button type="button" class="plate-card" data-plate="Textured PEI Plate">
          <span class="check-badge">✓</span>
          <div class="plate-visual textured"></div>
          <span class="plate-name">PEI Texturizada</span>
        </button>
        <button type="button" class="plate-card" data-plate="Cool Plate">
          <span class="check-badge">✓</span>
          <div class="plate-visual cool"></div>
          <span class="plate-name">Low-Temp / Fria</span>
        </button>
        <button type="button" class="plate-card" data-plate="Smooth PEI Plate">
          <span class="check-badge">✓</span>
          <div class="plate-visual smooth"></div>
          <span class="plate-name">PEI Lisa / Transfer</span>
        </button>
      </div>
      <label class="remember-chk" style="margin-top:4px;">
        <input id="chkPlateAutoLevel" type="checkbox">
        <span>Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)</span>
      </label>
    </div>
    <div class="modal-foot">
      <button id="plateModalCancel" type="button" class="btn-sm">Cancelar</button>
      <button id="btnSavePlate" type="button" class="btn-sm primary">Salvar</button>
    </div>
  </div>
</div>

<!-- MODAL: CONFIGURAÇÕES DO BICO -->
<div id="nozzleModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="nozzleModalTitle">
  <div class="modal-card wide" style="max-width:560px;">
    <div class="modal-head">
      <h3 id="nozzleModalTitle">Configurações do bico</h3>
      <button id="nozzleModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <div class="nozzle-grid" id="nozzleCards">
        <button type="button" class="nozzle-card" data-nz="0.4_hardened" data-label="0.4mm Aço end."><span class="check-badge">✓</span><span class="nz-size">0.4mm</span><span class="nz-mat">Aço endurecido</span></button>
        <button type="button" class="nozzle-card" data-nz="0.6_hardened" data-label="0.6mm Aço end."><span class="check-badge">✓</span><span class="nz-size">0.6mm</span><span class="nz-mat">Aço endurecido</span></button>
        <button type="button" class="nozzle-card" data-nz="0.8_hardened" data-label="0.8mm Aço end."><span class="check-badge">✓</span><span class="nz-size">0.8mm</span><span class="nz-mat">Aço endurecido</span></button>
        <button type="button" class="nozzle-card" data-nz="0.2_brass" data-label="0.2mm Latão"><span class="check-badge">✓</span><span class="nz-size">0.2mm</span><span class="nz-mat">Latão</span></button>
        <button type="button" class="nozzle-card" data-nz="0.25_brass" data-label="0.25mm Latão"><span class="check-badge">✓</span><span class="nz-size">0.25mm</span><span class="nz-mat">Latão</span></button>
        <button type="button" class="nozzle-card" data-nz="0.4_brass" data-label="0.4mm Latão"><span class="check-badge">✓</span><span class="nz-size">0.4mm</span><span class="nz-mat">Latão</span></button>
        <button type="button" class="nozzle-card" data-nz="0.6_brass" data-label="0.6mm Latão"><span class="check-badge">✓</span><span class="nz-size">0.6mm</span><span class="nz-mat">Latão</span></button>
        <button type="button" class="nozzle-card" data-nz="0.8_brass" data-label="0.8mm Latão"><span class="check-badge">✓</span><span class="nz-size">0.8mm</span><span class="nz-mat">Latão</span></button>
      </div>
    </div>
    <div class="modal-foot">
      <button id="nozzleModalCancel" type="button" class="btn-sm">Cancelar</button>
      <button id="btnSaveNozzle" type="button" class="btn-sm primary">Salvar</button>
    </div>
  </div>
</div>

<!-- MODAL: EDITAR FILAMENTO -->
<div id="slotModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="slotModalTitle">
  <div class="modal-card">
    <div class="modal-head">
      <h3 id="slotModalTitle">Editar Filamento — Canal 1</h3>
      <button id="slotModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <div class="modal-preview-row">
        <div id="slotModalPreview"></div>
        <div style="flex:1; min-width:0;">
          <div style="font-weight:600; font-size:13px;" id="slotModalSub">Canal 1</div>
          <div class="muted num" id="slotModalHex" style="margin-top:2px;">#ffffff</div>
        </div>
      </div>

      <div class="modal-field">
        <label>Cores rápidas</label>
        <div class="swatches" id="colorSwatches" aria-label="Cores rápidas"></div>
      </div>

      <div class="row-between">
        <div class="modal-field" style="flex:0 0 auto;">
          <label for="slotColorPicker">Cor personalizada</label>
          <input id="slotColorPicker" type="color" value="#ffffff" aria-label="Cor personalizada do filamento">
        </div>
        <div class="modal-field" style="flex:1 1 auto;">
          <label for="slotMatSelect">Material</label>
          <select id="slotMatSelect" aria-label="Tipo de filamento">
            <option value="PLA">PLA</option>
            <option value="PLA+">PLA+</option>
            <option value="PLA Silk">PLA Silk</option>
            <option value="PLA Matte">PLA Matte</option>
            <option value="PETG">PETG</option>
            <option value="TPU">TPU</option>
            <option value="ABS">ABS</option>
            <option value="ASA">ASA</option>
          </select>
        </div>
      </div>
    </div>
    <div class="modal-foot">
      <button id="slotModalCancel" type="button" class="btn-sm">Cancelar</button>
      <button id="btnSaveSlot" type="button" class="btn-sm primary">Salvar</button>
    </div>
  </div>
</div>

<!-- MODAL: ARQUIVOS DA IMPRESSORA / USB / NUVEM -->
<div id="filesModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="filesModalTitle">
  <div class="modal-card wide" style="max-width:660px;">
    <div class="modal-head">
      <div>
        <h3 id="filesModalTitle">Arquivos salvos</h3>
        <div class="muted" id="filesModalSub" style="font-size:11px; margin-top:2px;">Memória interna da impressora, USB e Nuvem Anycubic</div>
      </div>
      <div style="display:flex; gap:6px; align-items:center;">
        <button id="btnFilesReload" type="button" class="btn-sm">Atualizar</button>
        <button id="filesModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
      </div>
    </div>
    <div class="modal-body">
      <div class="files-toolbar">
        <div class="seg-group" id="filesTabGroup">
          <button type="button" data-src="local" class="active">Impressora</button>
          <button type="button" data-src="udisk">Pendrive (USB)</button>
          <button type="button" data-src="cloud">Nuvem (2 GB)</button>
        </div>
        <span class="muted num" id="filesCountInfo" style="font-size:11.5px;"></span>
      </div>

      <input id="filesSearchInput" type="text" class="files-search" placeholder="Filtrar arquivos por nome...">

      <div id="filesConfirmBar" class="files-confirm">
        <div id="filesConfirmText" style="font-size:12px; color:var(--fg); overflow:hidden; text-overflow:ellipsis;"></div>
        <div style="display:flex; gap:6px; flex-shrink:0;">
          <button id="btnFilesConfirmCancel" type="button" class="btn-sm ghost">Cancelar</button>
          <button id="btnFilesConfirmGo" type="button" class="btn-sm primary">Confirmar</button>
        </div>
      </div>

      <div id="filesListContainer" class="files-list">
        <div class="files-empty">Carregando arquivos...</div>
      </div>

      <div class="files-opts" title="Opções aplicadas ao iniciar impressão de um arquivo salvo">
        <span style="font-weight:600; color:var(--fg-muted);">Pré-impressão:</span>
        <label><input id="fChkLevel" type="checkbox"><span>Nivelamento</span></label>
        <label><input id="fChkRes" type="checkbox"><span>Ressonância</span></label>
        <label><input id="fChkTimelapse" type="checkbox"><span>Timelapse</span></label>
        <label><input id="fChkFlow" type="checkbox"><span>Fluxo</span></label>
      </div>
    </div>
  </div>
</div>

<!-- MODAL: PULAR PEÇAS NA MESA -->
<div id="skipObjectsModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="skipModalTitle">
  <div class="modal-card wide" style="max-width:760px;">
    <div class="modal-head">
      <h3 id="skipModalTitle">Pular peças na mesa</h3>
      <button id="skipModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body" style="display:flex; flex-direction:column; gap:10px;">
      <div class="row" style="justify-content:space-between; align-items:center; gap:8px;">
        <span id="skipSummary" class="muted" style="font-size:12px;">Carregando peças da impressão...</span>
        <button id="btnSkipRefresh" type="button" class="btn-sm">Atualizar</button>
      </div>
      <div style="display:grid; grid-template-columns: 280px 1fr; gap:12px; align-items:stretch;">
        <div id="skipPlateBox" style="position:relative; border:1px solid var(--border); border-radius:10px; background:#23262b; aspect-ratio:1/1; overflow:hidden; display:flex; align-items:center; justify-content:center;">
          <img id="skipPlateImg" alt="" style="display:none; width:100%; height:100%; object-fit:contain; opacity:0.88;">
          <svg id="skipPlateSvg" viewBox="0 0 250 250" style="width:100%; height:100%; display:block;"></svg>
          <div id="skipPlateHint" style="position:absolute; bottom:6px; left:8px; right:8px; font-size:10px; color:rgba(255,255,255,0.68); text-align:center; pointer-events:none;"></div>
        </div>
        <div style="display:flex; flex-direction:column; gap:8px; min-width:0;">
          <div id="skipObjectsList" style="height:260px; overflow:auto; display:flex; flex-direction:column; gap:5px; border:1px solid var(--border); border-radius:8px; padding:8px; background:var(--panel-2);"></div>
          <div id="skipConfirmBar" class="confirm" style="display:none;">
            <div id="skipConfirmText" style="font-size:12px;"></div>
            <div class="row" style="margin-top:8px; justify-content:flex-end; gap:8px;">
              <button id="btnSkipConfirmCancel" type="button" class="btn-sm">Cancelar</button>
              <button id="btnSkipConfirmGo" type="button" class="btn-sm danger-solid">Confirmar</button>
            </div>
          </div>
          <div class="row" style="justify-content:flex-end; gap:8px; margin-top:auto;">
            <button id="btnSkipClear" type="button" class="btn-sm">Limpar tudo</button>
            <button id="btnSkipSelected" type="button" class="danger" disabled>Pular selecionadas</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- MODAL: DIAGNÓSTICO MQTT -->
<div id="diagModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="diagModalTitle">
  <div class="modal-card wide">
    <div class="modal-head">
      <h3 id="diagModalTitle">Diagnóstico MQTT (payloads brutos)</h3>
      <button id="diagModalClose" type="button" class="btn-sm ghost" aria-label="Fechar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="modal-body">
      <pre id="raw" style="max-height:360px; margin:0;">-</pre>
    </div>
  </div>
</div>

<!-- Hidden legacy watch DOM nodes kept off-screen so original bridge callbacks never throw -->
<div class="sr-hidden" aria-hidden="true">
  <span id="watchDir"></span><span id="watchHint"></span>
  <button id="btnWatchEdit" type="button"></button><button id="btnRefreshFiles" type="button"></button>
  <div id="watchEdit"><input id="watchPath" type="text"><button id="watchSave" type="button"></button><button id="watchCancel" type="button"></button><div id="watchRoots"></div><div id="watchEditError"></div></div>
  <div id="fileList"></div>
  <div id="confirmBox"><div id="confirmText"></div><button id="confirmCancel" type="button"></button><button id="confirmGo" type="button"></button></div>
</div>

<script>
(function () {
  var hasOrca = !!(window.orca && window.orca.postMessage);
  var B = window.orca || { onMessage: function () {}, postMessage: function () {} };
  var lastStatus = null;
  var pendingControl = null;
  var currentUpload = null;
  var bridgeKey = "";
  var moveStep = 15;
  var selectedSlot = 0;
  var lightOn = false;
  var lastThumbUrl = "";
  var lastSpoolsSig = "";
  var camPC = null;
  var camWS = null;
  var camTimer = null;
  var camState = "idle";
  var camPendingCandidates = [];
  var camAG = null;

  function $(id) { return document.getElementById(id); }

  function applyTheme(theme) {
    var t = (theme === "light") ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem("acw-theme", t); } catch (e) {}
    var lbl = $("themeLabel");
    var ico = $("themeIcon");
    if (lbl) lbl.textContent = (t === "dark") ? "Claro" : "Escuro";
    if (ico) {
      ico.innerHTML = (t === "dark")
        ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>'
        : '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>';
    }
  }
  try { applyTheme(localStorage.getItem("acw-theme") || "dark"); } catch (e) { applyTheme("dark"); }
  $("btnTheme").onclick = function () {
    var nextT = (document.documentElement.getAttribute("data-theme") || "dark") === "dark" ? "light" : "dark";
    window._wbThemeManualLock = true;
    setTimeout(function () { window._wbThemeManualLock = false; }, 3500);
    applyTheme(nextT);
    B.postMessage({ type: "wb_set_print_prefs", _section: "theme", theme: nextT });
  };

  $("btnCamFs").onclick = function () {
    var el = $("camStage");
    if (!el) return;
    if (document.fullscreenElement) { try { document.exitFullscreen(); } catch (e) {} }
    else if (el.requestFullscreen) { try { el.requestFullscreen(); } catch (e) {} }
  };

  function set(id, value) {
    var el = $(id);
    if (!el) return;
    el.textContent = (value === null || value === undefined || value === "") ? "-" : value;
  }
  var noticeTimer = null;
  function showNotice(text, isError) {
    var el = $("notice");
    if (noticeTimer) { clearTimeout(noticeTimer); noticeTimer = null; }
    if (!text) { el.style.display = "none"; el.className = ""; el.textContent = ""; return; }
    el.textContent = text;
    el.className = isError ? "error" : "info";
    el.style.display = "block";
    noticeTimer = setTimeout(function () {
      el.style.display = "none";
      el.className = "";
      el.textContent = "";
    }, isError ? 5000 : 2500);
  }
  function age(sec) {
    if (sec === null || sec === undefined) return "-";
    if (sec < 90) return "há " + Math.round(sec) + "s";
    if (sec < 5400) return "há " + Math.round(sec / 60) + " min";
    return "há " + Math.round(sec / 3600) + "h";
  }
  function duration(minutes) {
    if (minutes === null || minutes === undefined) return null;
    var sec = Math.max(0, Math.round(minutes * 60));
    if (sec <= 0) return "0 min";
    if (sec < 60) return "<1 min";
    var h = Math.floor(sec / 3600);
    var m = Math.round((sec % 3600) / 60);
    if (m === 60) { h += 1; m = 0; }
    if (h) return h + "h " + (m ? m + "m" : "00m");
    return Math.max(1, m) + " min";
  }
  function formatEta(minutes) {
    if (minutes === null || minutes === undefined || minutes <= 0) return "-";
    var d = new Date(Date.now() + Math.round(minutes * 60) * 1000);
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  }
  function translateState(raw, stageObj) {
    if (stageObj && stageObj.label) {
      return { text: stageObj.label, cls: stageObj.cls || "warn" };
    }
    if (!raw) return { text: "Ociosa", cls: "off" };
    var s = String(raw).toLowerCase();
    var map = {
      printing: { text: "Imprimindo", cls: "ok" },
      busy: { text: "Imprimindo", cls: "ok" },
      print: { text: "Imprimindo", cls: "ok" },
      paused: { text: "Pausada", cls: "warn" },
      pause: { text: "Pausada", cls: "warn" },
      pausing: { text: "Pausando...", cls: "warn" },
      resuming: { text: "Retomando...", cls: "warn" },
      stopping: { text: "Parando...", cls: "warn" },
      downloading: { text: "Baixando arquivo", cls: "warn" },
      checking: { text: "Verificando arquivo", cls: "warn" },
      preheating: { text: "Pré-aquecendo", cls: "warn" },
      slicing: { text: "Fatiando", cls: "warn" },
      auto_leveling: { text: "Nivelando mesa", cls: "warn" },
      vibrating: { text: "Compensando vibração", cls: "warn" },
      flow_calibrating: { text: "Calibrando fluxo", cls: "warn" },
      drying: { text: "Secando filamento", cls: "warn" },
      drying_in_progress: { text: "Secando filamento", cls: "warn" },
      fod: { text: "Detectando objetos", cls: "warn" },
      waiting: { text: "Aguardando confirmação", cls: "warn" },
      hotbed_heating: { text: "Aquecendo mesa", cls: "warn" },
      hotbed_cooling: { text: "Resfriando mesa", cls: "warn" },
      hotbed_cooling_off: { text: "Resfriando mesa", cls: "warn" },
      nozzle_heating: { text: "Aquecendo bocal", cls: "warn" },
      nozzle_cooling: { text: "Resfriando bocal", cls: "warn" },
      nozzle_cooling_off: { text: "Resfriando bocal", cls: "warn" },
      ace_filament_feeding: { text: "Alimentando filamento", cls: "warn" },
      extfilbox_filament_feeding: { text: "Alimentando filamento", cls: "warn" },
      filament_cutting: { text: "Cortando filamento", cls: "warn" },
      ace_filament_unfeeding: { text: "Retraindo filamento", cls: "warn" },
      extfilbox_filament_unfeeding: { text: "Retraindo filamento", cls: "warn" },
      nozzle_purging: { text: "Purgando bocal", cls: "warn" },
      auto_refill: { text: "Recarga automática", cls: "warn" },
      frequency_sweeping: { text: "Varredura de ressonância", cls: "warn" },
      nozzle_wiping: { text: "Limpando bocal", cls: "warn" },
      z_offset_calibrating: { text: "Calibrando offset Z", cls: "warn" },
      wb2_status_filament_motion: { text: "Movendo filamento", cls: "warn" },
      wb2_status_axis_move: { text: "Movendo eixos", cls: "warn" },
      wb2_status_residue_clean: { text: "Limpando resíduos", cls: "warn" },
      wb2_status_z_compensation: { text: "Compensando eixo Z", cls: "warn" },
      free: { text: "Pronta", cls: "off" },
      idle: { text: "Pronta", cls: "off" },
      ready: { text: "Pronta", cls: "off" },
      error: { text: "Erro", cls: "err" },
      fault: { text: "Erro", cls: "err" }
    };
    if (map[s]) return map[s];
    if (s.indexOf("purg") >= 0 || s.indexOf("flush") >= 0) return { text: "Purgando bocal", cls: "warn" };
    if (s.indexOf("unfeed") >= 0 || s.indexOf("retract") >= 0 || s.indexOf("unload") >= 0) return { text: "Retraindo filamento", cls: "warn" };
    if (s.indexOf("feed") >= 0 || s.indexOf("load") >= 0) return { text: "Alimentando filamento", cls: "warn" };
    if (s.indexOf("cut") >= 0) return { text: "Cortando filamento", cls: "warn" };
    if (s.indexOf("wip") >= 0 || s.indexOf("clean") >= 0) return { text: "Limpando bocal", cls: "warn" };
    if (s.indexOf("download") >= 0) return { text: "Baixando arquivo", cls: "warn" };
    if (s.indexOf("heat") >= 0) return { text: "Aquecendo", cls: "warn" };
    if (s.indexOf("level") >= 0) return { text: "Nivelando mesa", cls: "warn" };
    if (s.indexOf("calib") >= 0) return { text: "Calibrando", cls: "warn" };
    return { text: raw, cls: "off" };
  }

  /* ---- Render 4 Real Filament Spools (SVG matching Kobra X RGB colors) ---- */
  function spoolSvg(rgb, empty, active) {
    var fill = empty ? "var(--spool-empty)" : ("rgb(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ")");
    var feedLine = active
      ? '<line x1="24" y1="2" x2="24" y2="14" stroke="' + fill + '" stroke-width="2.5" stroke-linecap="round"/>'
      : '';
    var strokeCol = (!empty && rgb[0] > 220 && rgb[1] > 220 && rgb[2] > 220) ? "var(--border)" : "rgba(0,0,0,0.22)";
    return '<svg class="spool-svg" viewBox="0 0 48 58" aria-hidden="true">'
      + feedLine
      + '<rect x="10" y="13" width="28" height="36" rx="5" fill="' + fill + '" stroke="' + strokeCol + '" stroke-width="1"/>'
      + '<ellipse cx="10" cy="31" rx="4.5" ry="18" fill="var(--spool-rim)" opacity="0.85"/>'
      + '<ellipse cx="38" cy="31" rx="4.5" ry="18" fill="var(--spool-rim)"/>'
      + '<ellipse cx="38" cy="31" rx="1.8" ry="6.5" fill="var(--surface)"/>'
      + '</svg>';
  }

  function rgbToHex(rgb) {
    if (!rgb || rgb.length < 3) return "#ffffff";
    return "#" + [rgb[0], rgb[1], rgb[2]].map(function (v) {
      return Math.max(0, Math.min(255, Number(v) || 0)).toString(16).padStart(2, "0");
    }).join("");
  }
  function hexToRgb(hex) {
    var h = String(hex || "").replace("#", "");
    if (h.length !== 6) return [255, 255, 255];
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  }
  var QUICK_COLORS = [
    ["#ffffff", "Branco"], ["#1f2328", "Preto"], ["#009639", "Verde"],
    ["#ff7f32", "Laranja"], ["#d62828", "Vermelho"], ["#1d63dc", "Azul"],
    ["#f2c94c", "Amarelo"], ["#c9a227", "Dourado"], ["#7f8c8d", "Cinza"], ["#e0569c", "Rosa"]
  ];
  var lastSlots = [];
  var lastPrefs = {
    plate_type: "Textured PEI Plate",
    plate_label: "PEI Texturizada",
    plate_changed: false,
    auto_leveling: false,
    vibration_compensation: false,
    flow_calibration: false
  };

  function updateModalPreview() {
    var hex = $("slotColorPicker").value || "#ffffff";
    var rgb = hexToRgb(hex);
    var mat = $("slotMatSelect").value || "PLA";
    $("slotModalPreview").innerHTML = spoolSvg(rgb, false, false);
    $("slotModalHex").textContent = hex.toUpperCase() + " · " + mat;
  }

  function openSlotModal(slotIdx) {
    if (slotIdx !== undefined && slotIdx !== null) selectedSlot = slotIdx;
    var s = lastSlots[selectedSlot];
    var hex = (s && s.rgb && !s.empty) ? rgbToHex(s.rgb) : "#ffffff";
    var mat = (s && !s.empty && s.material) ? s.material : "PLA";
    $("slotColorPicker").value = hex;
    var sel = $("slotMatSelect");
    var exists = Array.prototype.some.call(sel.options, function (o) { return o.value === mat; });
    sel.value = exists ? mat : "PLA";
    $("slotModalTitle").textContent = "Editar Filamento — Canal " + (selectedSlot + 1);
    $("slotModalSub").textContent = "Canal " + (selectedSlot + 1) + (s && s.active ? " (ativo no bico)" : "");
    updateModalPreview();
    $("slotModal").classList.add("open");
  }

  function closeSlotModal() {
    $("slotModal").classList.remove("open");
  }

  var pendingPlate = "Textured PEI Plate";
  var pendingNozzleId = "0.4_hardened";
  var pendingNozzleLabel = "0.4mm Aço end.";

  function openModal(id) { $(id).classList.add("open"); }
  function closeModal(id) { $(id).classList.remove("open"); }
  function closeAllModals() {
    ["slotModal", "diagModal", "assistModal", "aiModal", "calibModal", "plateModal", "nozzleModal", "filesModal", "skipObjectsModal"].forEach(closeModal);
  }
  function openDiagModal() { openModal("diagModal"); }
  function closeDiagModal() { closeModal("diagModal"); }

  function updateCalibSummary() {
    var mins = 0;
    [
      ["chkCalibPid", "rowCalibPid"],
      ["chkCalibRes", "rowCalibRes"],
      ["chkCalibLevel", "rowCalibLevel"],
      ["chkCalibNoise", "rowCalibNoise"]
    ].forEach(function (pair) {
      var chk = $(pair[0]);
      var row = $(pair[1]);
      if (row) row.classList.toggle("checked", !!(chk && chk.checked));
      if (chk && chk.checked) mins += Number(chk.getAttribute("data-mins") || 0);
    });
    $("calibTotalMins").textContent = "Tempo estimado " + mins + " minutos";
  }

  function renderPrintPrefs(prefs) {
    if (!prefs) return;
    lastPrefs = prefs;
    if (prefs.plate_label) set("devBedType", prefs.plate_label);
    if (prefs.nozzle_label) set("devNozzle", prefs.nozzle_label);

    var anyCalib = !!(prefs.auto_leveling || prefs.vibration_compensation || prefs.calib_pid || prefs.calib_noise);
    var anyAI = !!(prefs.ai_spaghetti || prefs.ai_foreign);
    var anyAssist = !!(prefs.assist_auto_feed);
    $("btnOpenCalib").classList.toggle("has-active", anyCalib);
    $("btnOpenAI").classList.toggle("has-active", anyAI);
    $("btnOpenAssist").classList.toggle("has-active", anyAssist);

    var cloudBtn = $("btnSaveCloud");
    if (cloudBtn) {
      var saveCloud = !!prefs.save_to_cloud;
      cloudBtn.textContent = saveCloud ? "Salvar" : "Não salvar";
      cloudBtn.className = saveCloud ? "btn-sm primary" : "btn-sm ghost";
    }

    var hint = $("calibHint");
    if (hint) {
      if (prefs.auto_leveling && prefs.plate_changed) {
        hint.textContent = "Placa alterada (" + (prefs.plate_label || "") + ") → Auto Leveling ativo para a próxima impressão.";
      } else if (anyCalib) {
        hint.textContent = "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.";
      } else {
        hint.textContent = "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.";
      }
    }
  }

  function renderFilaments(fil) {
    fil = fil || {};
    var slots = fil.slots || [];
    if (!slots.length) {
      slots = [0, 1, 2, 3].map(function (i) {
        return { index: i, number: i + 1, rgb: null, material: "Vazio", empty: true, active: false };
      });
    }
    lastSlots = slots;
    var sig = JSON.stringify(slots) + "|" + selectedSlot;
    if (sig === lastSpoolsSig) return;
    lastSpoolsSig = sig;

    var grid = $("spoolsGrid");
    grid.innerHTML = "";
    var activeNum = null;
    var jobNums = [];
    slots.forEach(function (s) {
      if (s.active) activeNum = s.number;
      if (s.in_job) jobNums.push(s.number);
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "spool-slot"
        + (s.active ? " active-feed" : "")
        + (s.in_job ? " in-job" : "")
        + (selectedSlot === s.index ? " selected" : "");
      btn.title = s.empty
        ? ("Canal " + s.number + ": vazio (clique para selecionar)")
        : ("Canal " + s.number + ": " + s.material + (s.active ? " (em uso no bico)" : (s.in_job ? " (na tarefa atual)" : "")));
      var badge = s.active
        ? '<span class="spool-badge active">Em uso</span>'
        : (s.in_job ? '<span class="spool-badge in-job">Na tarefa</span>' : '');
      btn.innerHTML = spoolSvg(s.rgb, s.empty, s.active)
        + '<span class="spool-mat">' + (s.empty ? "Vazio" : s.material) + '</span>'
        + '<span class="spool-idx">' + s.number + '</span>'
        + badge;
      btn.onclick = function () {
        selectedSlot = s.index;
        lastSpoolsSig = "";
        renderFilaments(fil);
        updateControlsState();
      };
      btn.ondblclick = function () {
        selectedSlot = s.index;
        openSlotModal(s.index);
      };
      grid.appendChild(btn);
    });
    if (activeNum) {
      $("activeSlotLabel").textContent = "Canal " + activeNum + " em uso";
    } else if (jobNums.length) {
      $("activeSlotLabel").textContent = (jobNums.length === 1 ? "Canal " : "Canais ") + jobNums.join(", ") + " na tarefa";
    } else {
      $("activeSlotLabel").textContent = slots.length + " canais";
    }
    var dryEl = $("aceDryInfo");
    if (dryEl) {
      var boxes = Array.isArray(fil.ace_boxes) ? fil.ace_boxes : [];
      if (!boxes.length) {
        dryEl.style.display = "none";
        dryEl.textContent = "";
      } else {
        dryEl.textContent = boxes.map(function (b) {
          var txt = "Secadora ACE Pro " + (b.index + 1) + ": ";
          if (b.drying && b.drying.active) {
            txt += "secando " + (b.drying.target_temp || "--") + "°C";
            if (b.drying.remain_time != null) txt += " · restam " + b.drying.remain_time + " min";
          } else {
            txt += "desligada";
          }
          if (b.temp != null) txt += " · interior " + b.temp + "°C";
          return txt;
        }).join("  |  ");
        dryEl.style.display = "block";
      }
    }
  }

  function updateControlsState() {
    var d = lastStatus || {};
    var online = !!(d.login && d.printer && d.printer.online);
    var printing = !!d.printing;
    var idleReady = online && !printing;

    var job = d.job || {};
    var busy = !!job.busy;
    $("btnPause").disabled = !(job.can_pause && !busy);
    $("btnResume").disabled = !(job.can_resume && !busy);
    if ($("btnSkipObjects")) $("btnSkipObjects").disabled = !(job.can_skip && !busy);
    $("btnStopPrint").disabled = !(job.can_stop && !busy);

    var hint;
    if (!d.login) hint = "Faça login para controlar.";
    else if (!d.printer || !d.printer.name) hint = "Selecione uma impressora.";
    else if (!d.printer.online) hint = "Impressora offline na nuvem.";
    else if (busy) hint = "Enviando comando...";
    else if (job.active) hint = job.paused ? "Impressão pausada." : ("Job #" + (job.id == null ? "-" : job.id));
    else hint = "Controles disponíveis durante impressão.";
    $("jobHint").textContent = hint;

    if (pendingControl) {
      var stillAllowed = pendingControl === "pause" ? job.can_pause
        : pendingControl === "resume" ? job.can_resume : job.can_stop;
      if (!job.active || busy || !stillAllowed) hideControlConfirm();
    }

    // Temperatures & fan & light work online (idle or printing)
    $("btnSetNozzle").disabled = !online;
    $("btnSetBed").disabled = !online;
    $("btnLight").disabled = !online;
    document.querySelectorAll("#fanGroup button").forEach(function (b) { b.disabled = !online; });
    if ($("fanSlider")) $("fanSlider").disabled = !online;
    if ($("inFan")) $("inFan").disabled = !online;
    if ($("btnSetFan")) $("btnSetFan").disabled = !online;

    // Speed mode only during active print
    document.querySelectorAll("#speedGroup button").forEach(function (b) { b.disabled = !(online && printing); });

    // Motion / Home / Extruder only when IDLE (safety lock!)
    document.querySelectorAll("[data-axis]").forEach(function (b) { b.disabled = !idleReady; });
    if ($("btnUnlockMotors")) $("btnUnlockMotors").disabled = !idleReady;
    $("btnFeed").disabled = !idleReady;
    $("btnRetract").disabled = !idleReady;
    $("btnEditSlot").disabled = !online;
    $("btnSaveSlot").disabled = !online;
    $("btnEditSlot").textContent = "Editar Canal " + (selectedSlot + 1);
    var exNum = $("extruderSlotNum");
    if (exNum) exNum.textContent = String(selectedSlot + 1);
    $("motionHint").textContent = !online ? "Offline"
      : printing ? "Bloqueado na impressão" : "Pronto";
  }

  function showControlConfirm(action) {
    var d = lastStatus || {};
    var job = d.job || {};
    var allowed = action === "pause" ? job.can_pause : action === "resume" ? job.can_resume : job.can_stop;
    if (!job.active || job.busy || !allowed) return;
    pendingControl = action;
    var file = job.file || (d.print && d.print.file) || "a impressão atual";
    var printer = (d.printer && d.printer.name) || "a impressora";
    var text = action === "stop"
      ? ("Parar '" + file + "' na " + printer + " agora? A impressão será cancelada definitivamente.")
      : action === "pause" ? ("Pausar '" + file + "' na " + printer + "?")
      : ("Retomar '" + file + "' na " + printer + "?");
    $("controlConfirmText").textContent = text;
    var go = $("controlConfirmGo");
    go.textContent = action === "stop" ? "Parar impressão" : action === "pause" ? "Pausar" : "Retomar";
    go.className = action === "stop" ? "btn-sm danger-solid" : "btn-sm primary";
    var box = $("controlConfirm");
    box.className = action === "stop" ? "confirm stop" : "confirm";
    box.style.display = "block";
  }
  function hideControlConfirm() { pendingControl = null; $("controlConfirm").style.display = "none"; }

  function renderBridge(b) {
    b = b || {};
    bridgeKey = b.api_key || "";
    var badge = $("bridgeBadge");
    if (b.running) { badge.textContent = "Ponte ativa"; badge.className = "badge ok"; }
    else if (b.error) { badge.textContent = "Ponte erro"; badge.className = "badge err"; }
    else { badge.textContent = "Ponte..."; badge.className = "badge off"; }
    $("bridgePort").textContent = b.port || 5766;
    $("bridgeHost").textContent = (b.host || "127.0.0.1") + ":" + (b.port || 5766);
    $("bridgeKey").textContent = bridgeKey || "";
    var err = $("bridgeError");
    if (b.error) { err.textContent = b.error; err.style.display = "block"; }
    else { err.textContent = ""; err.style.display = "none"; }
  }

  function copyBridgeKey() {
    if (!bridgeKey) { showNotice("A ponte local ainda está iniciando.", true); return; }
    function done(ok) { showNotice(ok ? "API Key copiada." : "Não foi possível copiar a chave.", !ok); }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(bridgeKey).then(function () { done(true); }, function () { done(false); });
      return;
    }
    var area = document.createElement("textarea");
    area.value = bridgeKey; area.style.position = "fixed"; area.style.opacity = "0";
    document.body.appendChild(area); area.select();
    var ok = false; try { ok = document.execCommand("copy"); } catch (e) {}
    document.body.removeChild(area); done(ok);
  }

  var uploadHideTimer = null;
  function renderUpload(up) {
    currentUpload = up || null;
    var box = $("uploadBox");
    if (uploadHideTimer) { clearTimeout(uploadHideTimer); uploadHideTimer = null; }
    if (!up || (!up.phase && !up.done)) { box.style.display = "none"; return; }
    box.style.display = "block";
    var pct = (up.percent == null) ? 0 : Math.max(0, Math.min(100, up.percent));
    $("uploadBar").style.width = (up.done && up.ok !== false ? 100 : pct) + "%";
    $("uploadBar").style.background = up.phase === "error" ? "var(--danger)" : "";
    $("uploadPct").textContent = Math.round(up.done && up.ok !== false ? 100 : pct) + "%";
    var labels = {
      lock: "Reservando espaço na nuvem", upload: "Enviando G-code", claim: "Registrando na nuvem",
      unlock: "Finalizando envio", start: "Iniciando impressão", done: "Envio concluído", error: "Falha no envio"
    };
    $("uploadPhase").textContent = (labels[up.phase] || "Processando") + (up.name ? (": " + up.name) : "");
    if (up.done && up.ok !== false) {
      uploadHideTimer = setTimeout(function () { box.style.display = "none"; }, 3000);
    }
  }

  function renderPrinters(d) {
    var box = $("picker"); box.style.display = "block";
    var list = $("pickerList"); list.innerHTML = "";
    if (d.error) { list.innerHTML = '<div class="muted">' + d.error.replace(/</g, "&lt;") + "</div>"; return; }
    var items = d.items;
    if (typeof items === "string") { try { items = JSON.parse(items); } catch (e) { items = []; } }
    if (!Array.isArray(items) || !items.length) {
      list.innerHTML = '<div class="muted">Nenhuma impressora FDM nesta conta.</div>';
      return;
    }
    items.forEach(function (p) {
      var row = document.createElement("button");
      row.type = "button"; row.className = "printer-choice";
      var badge = p.online ? '<span class="badge ok">Online</span>' : '<span class="badge off">Offline</span>';
      row.innerHTML = '<span><b>' + (p.name || "Impressora").replace(/</g, "&lt;") + '</b> <span class="muted">' + (p.model || "") + "</span></span>" + badge;
      row.onclick = function () {
        if (camState !== "idle") { camCleanup(); camIdle("Trocando impressora..."); }
        list.innerHTML = '<div class="muted">Selecionando...</div>';
        B.postMessage({ type: "pick_printer", id: p.id });
      };
      list.appendChild(row);
    });
  }

  /* ---- Camera WebRTC (KVS + Agora) ---- */
  function camSetBadge(text, cls) { var b = $("camBadge"); b.textContent = text; b.className = "badge " + (cls || "off"); }
  function camSetPlaceholder(msg) {
    var ph = $("camPlaceholder"); if (!ph) return;
    var span = ph.querySelector("span"); if (span) span.textContent = msg; else ph.textContent = msg;
  }
  function camCleanup() {
    if (camTimer) { clearTimeout(camTimer); camTimer = null; }
    var pc = camPC; camPC = null; if (pc) { try { pc.close(); } catch (e) {} }
    var ws = camWS; camWS = null; if (ws) { try { ws.close(); } catch (e) {} }
    var ag = camAG; camAG = null;
    if (ag) { if (ag.ping) { clearInterval(ag.ping); ag.ping = null; } if (ag.ws) { try { ag.ws.close(); } catch (e) {} } }
    camPendingCandidates = [];
    var video = $("camVideo");
    try { video.pause(); } catch (e) {}
    try { video.srcObject = null; } catch (e) {}
  }
  function camIdle(text) {
    camState = "idle"; camSetBadge("Desligada", "off");
    camSetPlaceholder(text || "Câmera desligada. Clique em Iniciar para abrir o vídeo ao vivo.");
    $("camPlaceholder").style.display = "flex"; $("camStats").textContent = ""; updateCameraControls();
  }
  function camFail(message) {
    var wasError = camState === "error"; camCleanup(); camState = "error";
    camSetBadge("Erro", "err"); camSetPlaceholder("Câmera indisponível.");
    $("camPlaceholder").style.display = "flex";
    $("camError").textContent = message || "Não foi possível abrir o vídeo.";
    $("camError").style.display = "block"; updateCameraControls();
    if (!wasError) B.postMessage({ type: "webcam_failed" });
  }
  function camStart() {
    if (camState === "starting" || camState === "connecting") return;
    camCleanup(); camState = "starting"; camSetBadge("Abrindo...", "warn");
    camSetPlaceholder("Abrindo câmera da impressora...");
    $("camPlaceholder").style.display = "flex"; $("camError").style.display = "none"; $("camStats").textContent = "";
    updateCameraControls(); B.postMessage({ type: "webcam_start" });
  }
  function camStop(silent) {
    var wasActive = camState !== "idle"; camCleanup();
    camIdle("Câmera desligada. Clique em Iniciar para abrir o vídeo ao vivo.");
    $("camError").style.display = "none";
    if (!silent && wasActive) B.postMessage({ type: "webcam_stop" });
  }
  function camSendIce(candidate) {
    if (!camWS || camWS.readyState !== 1) return;
    try { camWS.send(JSON.stringify({ action: "ICE_CANDIDATE", messagePayload: btoa(JSON.stringify(candidate)) })); } catch (e) {}
  }
  async function camConnect(cfg) {
    camCleanup(); camState = "connecting"; camSetBadge("Conectando...", "warn");
    camSetPlaceholder("Conectando à câmera..."); $("camPlaceholder").style.display = "flex";
    $("camError").style.display = "none"; $("camStats").textContent = ""; updateCameraControls();
    var pc = new RTCPeerConnection({ iceServers: (cfg && cfg.ice_servers) || [], bundlePolicy: "max-bundle" });
    camPC = pc; var video = $("camVideo");
    video.onloadeddata = function () {
      if (camPC !== pc) return;
      if (camTimer) { clearTimeout(camTimer); camTimer = null; }
      camState = "live"; camSetBadge("Ao vivo", "ok"); $("camPlaceholder").style.display = "none";
      $("camStats").textContent = video.videoWidth + "×" + video.videoHeight; updateCameraControls();
      B.postMessage({ type: "webcam_viewing" });
    };
    pc.ontrack = function (ev) {
      if (camPC !== pc) return;
      var stream = (ev.streams && ev.streams.length) ? ev.streams[0] : null;
      if (!stream) { try { stream = new MediaStream([ev.track]); } catch (e) {} }
      if (!stream) return;
      video.srcObject = stream; var p = video.play(); if (p && p.catch) p.catch(function () {});
    };
    pc.onconnectionstatechange = function () { if (camPC === pc && pc.connectionState === "failed") camFail("Conexão perdida. Clique em Reconectar."); };
    try {
      var caps = RTCRtpReceiver.getCapabilities("video");
      var h264 = ((caps && caps.codecs) || []).filter(function (c) { return (c.mimeType || "").toLowerCase() === "video/h264"; });
      var tr = pc.addTransceiver("video", { direction: "recvonly" });
      if (h264.length && tr.setCodecPreferences) tr.setCodecPreferences(h264);
    } catch (e) { try { pc.addTransceiver("video", { direction: "recvonly" }); } catch (e2) {} }
    var ws = new WebSocket(cfg.wss_url); camWS = ws; var offerSent = false;
    ws.onmessage = async function (ev) {
      if (camWS !== ws) return;
      var msg; try { msg = JSON.parse(ev.data); } catch (e) { return; }
      var kind = msg.messageType || msg.action;
      if (kind === "SDP_ANSWER") {
        try { var b = JSON.parse(atob(msg.messagePayload)); await pc.setRemoteDescription({ type: b.type || "answer", sdp: b.sdp }); }
        catch (e) { camFail("Erro vídeo: " + e.message); }
      } else if (kind === "ICE_CANDIDATE") {
        try { var c = JSON.parse(atob(msg.messagePayload)); if (c && c.candidate) await pc.addIceCandidate(c); } catch (e) {}
      }
    };
    ws.onclose = function () { if (camWS === ws && camState === "connecting") camFail("Sinalização encerrada."); };
    ws.onerror = function () { if (camWS === ws && camState === "connecting") camFail("Falha de sinalização."); };
    try {
      await new Promise(function (resolve, reject) {
        var t = setTimeout(function () { reject(new Error("tempo limite")); }, 12000);
        ws.onopen = function () { clearTimeout(t); resolve(); };
      });
    } catch (e) { camFail("Erro sinalização: " + e.message); return; }
    if (camWS !== ws) return;
    pc.onicecandidate = function (ev) { if (!ev.candidate) return; var c = ev.candidate.toJSON(); if (offerSent) camSendIce(c); else camPendingCandidates.push(c); };
    var offer;
    try { offer = await pc.createOffer(); await pc.setLocalDescription(offer); } catch (e) { camFail("Erro oferta: " + e.message); return; }
    await new Promise(function (resolve) {
      if (pc.iceGatheringState === "complete") return resolve();
      var done = false; function fin() { if (!done) { done = true; resolve(); } }
      pc.onicegatheringstatechange = function () { if (pc.iceGatheringState === "complete") fin(); };
      setTimeout(fin, 8000);
    });
    if (camPC !== pc) return;
    try {
      offerSent = true;
      ws.send(JSON.stringify({ action: "SDP_OFFER", messagePayload: btoa(unescape(encodeURIComponent(JSON.stringify({ type: "offer", sdp: pc.localDescription.sdp })))) }));
    } catch (e) { camFail("Erro oferta: " + e.message); return; }
    camPendingCandidates.forEach(camSendIce); camPendingCandidates = [];
    camTimer = setTimeout(function () { if (camPC === pc && camState !== "live") camFail("Sem vídeo. Verifique se a câmera não está aberta no celular."); }, (cfg && cfg.first_frame_timeout) || 20000);
  }
  async function camConnectAgora(cfg) {
    camCleanup(); camState = "connecting"; camSetBadge("Conectando...", "warn");
    camSetPlaceholder("Entrando no canal Agora..."); $("camPlaceholder").style.display = "flex";
    $("camError").style.display = "none"; $("camStats").textContent = ""; updateCameraControls();
    var pc = new RTCPeerConnection({ iceServers: [], bundlePolicy: "max-bundle" });
    camPC = pc; var video = $("camVideo");
    video.onloadeddata = function () {
      if (camPC !== pc) return;
      if (camTimer) { clearTimeout(camTimer); camTimer = null; }
      camState = "live"; camSetBadge("Ao vivo", "ok"); $("camPlaceholder").style.display = "none";
      $("camStats").textContent = video.videoWidth + "×" + video.videoHeight; updateCameraControls();
      B.postMessage({ type: "webcam_viewing" });
    };
    pc.ontrack = function (ev) {
      if (camPC !== pc) return;
      var stream = (ev.streams && ev.streams.length) ? ev.streams[0] : null;
      if (!stream) { try { stream = new MediaStream([ev.track]); } catch (e) {} }
      if (!stream) return;
      video.srcObject = stream; var p = video.play(); if (p && p.catch) p.catch(function () {});
    };
    pc.onconnectionstatechange = function () { if (camPC === pc && pc.connectionState === "failed") camFail("Conexão perdida. Clique em Reconectar."); };
    try {
      var caps = RTCRtpReceiver.getCapabilities("video");
      var h264 = ((caps && caps.codecs) || []).filter(function (c) { var m = (c.mimeType || "").toLowerCase(); return m === "video/h264" || m === "video/rtx"; });
      var tr = pc.addTransceiver("video", { direction: "recvonly" });
      if (h264.length && tr.setCodecPreferences) tr.setCodecPreferences(h264);
    } catch (e) { try { pc.addTransceiver("video", { direction: "recvonly" }); } catch (e2) {} }
    var offer;
    try { offer = await pc.createOffer(); await pc.setLocalDescription(offer); } catch (e) { camFail("Erro oferta: " + e.message); return; }
    await new Promise(function (resolve) {
      if (pc.iceGatheringState === "complete") return resolve();
      var done = false; function fin() { if (!done) { done = true; resolve(); } }
      pc.onicegatheringstatechange = function () { if (pc.iceGatheringState === "complete") fin(); };
      setTimeout(fin, 8000);
    });
    if (camPC !== pc) return;
    B.postMessage({ type: "webcam_agora_offer", sdp: pc.localDescription.sdp });
    camTimer = setTimeout(function () { if (camPC === pc && camState !== "live") camFail("Sem vídeo Agora. Feche a câmera no app do celular e tente novamente."); }, (cfg && cfg.first_frame_timeout) || 45000);
  }
  function camAgoraJoin(d) {
    if (!camPC) return;
    if (camAG) { var old = camAG; camAG = null; if (old.ping) clearInterval(old.ping); if (old.ws) { try { old.ws.close(); } catch (e) {} } }
    var ws; try { ws = new WebSocket(d.ws_url); } catch (e) { camFail("Erro Agora: " + e.message); return; }
    var ag = { ws: ws, ping: null, session: d.session }; camAG = ag;
    ws.onopen = function () {
      if (camAG !== ag) return;
      try { ws.send(d.join); } catch (e) { camFail("Erro Agora: " + e.message); return; }
      ag.ping = setInterval(function () {
        if (camAG !== ag || ws.readyState !== 1) return;
        try { ws.send(JSON.stringify({ _id: Math.random().toString(16).slice(2, 8), _type: "ping" })); } catch (e) {}
      }, 3000);
    };
    ws.onmessage = function (ev) { if (camAG === ag) B.postMessage({ type: "webcam_agora_frame", data: ev.data }); };
    ws.onclose = function () { if (camAG === ag) camFail("Conexão Agora encerrada."); };
  }
  function camAgoraSend(d) { if (camAG && camAG.ws.readyState === 1) { try { camAG.ws.send(d.message); } catch (e) {} } }
  function camAgoraAnswer(d) {
    if (!camPC || (camAG && d.session !== undefined && camAG.session !== d.session)) return;
    var pc = camPC;
    pc.setRemoteDescription({ type: "answer", sdp: d.sdp }).catch(function (e) { if (camPC === pc) camFail("Erro Agora: " + (e && e.message ? e.message : e)); });
  }
  function renderWebcam(d) {
    if (!d) return;
    if (d.state === "ready") {
      var setup = (d.mode === "agora") ? camConnectAgora : camConnect;
      setup(d).catch(function (e) { camFail("Erro câmera: " + (e && e.message ? e.message : e)); });
      return;
    }
    if (d.state === "error") { camFail(d.error || "Não foi possível iniciar a câmera."); return; }
    if (d.state === "idle") { camCleanup(); if (camState !== "idle") camIdle(); return; }
    if (d.state === "starting" && camState === "idle") {
      camState = "starting"; camSetBadge("Abrindo...", "warn"); camSetPlaceholder("Abrindo câmera...");
      $("camPlaceholder").style.display = "flex"; updateCameraControls();
    }
  }
  function updateCameraControls() {
    var d = lastStatus || {};
    var online = !!(d.login && d.printer && d.printer.name && d.printer.online && d.monitoring);
    var active = camState === "starting" || camState === "connecting" || camState === "live";
    $("btnCamStart").disabled = !online || active;
    $("btnCamReconnect").disabled = !active && camState !== "error";
    $("btnCamStop").disabled = !active && camState !== "error";
    var hint = !d.login ? "Faça login para usar a câmera."
      : !(d.printer && d.printer.online) ? "Impressora offline na Anycubic Cloud."
      : camState === "live" ? "Transmissão ao vivo ativa."
      : (camState === "starting" || camState === "connecting") ? "Estabelecendo transmissão..."
      : camState === "error" ? "Feche a câmera no app do celular e tente novamente."
      : "Visualização via nuvem sem interferir na impressão ativa.";
    $("camHint").textContent = hint;
  }

  function render(d) {
    if (typeof d === "string") { try { d = JSON.parse(d); } catch (e) { return; } }
    if (d && d.type === "printers") { if (d.closed) { $("picker").style.display = "none"; return; } renderPrinters(d); return; }
    if (d && d.type === "upload") { renderUpload(d); if (d.done && d.message) showNotice(d.message, d.ok === false); return; }
    if (d && d.type === "webcam") { renderWebcam(d); return; }
    if (d && d.type === "webcam_agora_join") { camAgoraJoin(d); return; }
    if (d && d.type === "webcam_agora_answer") { camAgoraAnswer(d); return; }
    if (d && d.type === "webcam_agora_send") { camAgoraSend(d); return; }
    if (!d || d.type !== "status") { if (d && d.type === "notice") showNotice(d.text, !!d.error); return; }

    lastStatus = d;
    renderBridge(d.bridge || {});
    renderUpload(d.upload || null);
    renderFilaments(d.filaments || {});
    if (d.print_prefs) renderPrintPrefs(d.print_prefs);
    updateControlsState();
    updateCameraControls();

    var printer = d.printer || {};
    $("printerName").textContent = printer.name || "Sem impressora";
    set("printerModel", printer.model || "Anycubic Kobra X");

    var dev = d.device_info || {};
    set("devFirmware", dev.firmware ? ("V " + dev.firmware) : "-");
    set("devCn", dev.cn || "-");
    $("devCn").title = dev.cn || "";
    var usageParts = [];
    if (dev.total_time) usageParts.push(dev.total_time);
    if (dev.material_used) usageParts.push(dev.material_used);
    set("devUsage", usageParts.length ? usageParts.join(" · ") : "-");

    var prev = d.job_preview || {};
    if (prev.bed_type && !(d.print_prefs && d.print_prefs.plate_label)) set("devBedType", prev.bed_type);
    if (prev.nozzle_label && !(d.print_prefs && d.print_prefs.nozzle_label)) set("devNozzle", prev.nozzle_label);

    // 3D Model Thumbnail
    var imgUrl = prev.img || "";
    var thumbEl = $("jobThumb");
    var emptyEl = $("jobThumbEmpty");
    if (imgUrl && imgUrl !== lastThumbUrl) {
      lastThumbUrl = imgUrl;
      thumbEl.onload = function () { thumbEl.style.display = "block"; emptyEl.style.display = "none"; };
      thumbEl.onerror = function () { thumbEl.style.display = "none"; emptyEl.style.display = "flex"; };
      thumbEl.src = imgUrl;
    } else if (!imgUrl) {
      lastThumbUrl = "";
      thumbEl.style.display = "none";
      emptyEl.style.display = "flex";
    }

    var badge = $("conn");
    var dot = $("liveDot");
    var mqtt = d.mqtt || {};
    var hasData = mqtt.last_message != null;
    if (mqtt.error) { badge.textContent = "Erro"; badge.className = "badge err"; dot.className = "status-dot err"; }
    else if (mqtt.connected && hasData && !mqtt.stale) { badge.textContent = "Ao vivo"; badge.className = "badge ok"; dot.className = "status-dot ok"; }
    else if (mqtt.connected && hasData) { badge.textContent = "Sem sinal"; badge.className = "badge warn"; dot.className = "status-dot warn"; }
    else if (mqtt.connected) { badge.textContent = "Aguardando"; badge.className = "badge off"; dot.className = "status-dot"; }
    else if (d.monitoring) { badge.textContent = "Conectando..."; badge.className = "badge warn"; dot.className = "status-dot warn"; }
    else { badge.textContent = "Inativo"; badge.className = "badge off"; dot.className = "status-dot"; }

    $("loginState").textContent = d.login ? (d.email || "Conta Anycubic") : "Desconectado";
    $("signinBlock").style.display = d.login ? "none" : "block";
    var pp = d.pending_print;
    var ppBar = $("pendingPrintBar");
    if (ppBar) {
      if (pp && pp.file_id) {
        $("pendingPrintName").textContent = pp.name || ("Arquivo #" + pp.file_id);
        ppBar.style.display = "flex";
      } else {
        ppBar.style.display = "none";
      }
    }

    var upd = d.updater || null;
    if (upd) {
      var verLbl = $("pluginVersionLabel");
      if (verLbl && upd.current_version) {
        verLbl.textContent = "Workbench v" + upd.current_version;
      }
      var btnUpd = $("btnCheckUpdate");
      if (btnUpd) {
        var checking = upd.status === "checking";
        btnUpd.disabled = checking;
        btnUpd.textContent = checking ? "Verificando..." : (upd.restart_required ? "Reiniciar" : "Atualizar");
      }
      var updBar = $("updateBar");
      if (updBar && !window._wbUpdateDismissed) {
        if (upd.restart_required) {
          $("updateBarTitle").textContent = "Atualizado para v" + (upd.latest_version || "") + "!";
          $("updateBarMsg").textContent = "Reinicie o OrcaSlicer para ativar a nova versão.";
          updBar.style.display = "flex";
        } else {
          updBar.style.display = "none";
        }
      }
    }

    if (typeof renderPrinterFiles === "function") {
      renderPrinterFiles(d);
      renderSkipObjects(d);
    }
    if (d.print_prefs && d.print_prefs.language && !window._wbLangManualLock) {
      currentLang = (["pt","en","es","de","fr","it","zh","ru","ja"].indexOf(d.print_prefs.language) >= 0) ? d.print_prefs.language : "pt";
    }
    if (d.print_prefs && d.print_prefs.theme && !window._wbThemeManualLock) {
      var savedT = (d.print_prefs.theme === "light") ? "light" : "dark";
      if ((document.documentElement.getAttribute("data-theme") || "dark") !== savedT) {
        applyTheme(savedT);
      }
    }

    var temps = d.temps || {};
    var nt = temps.nozzle_target != null ? temps.nozzle_target : prev.slice_nozzle_temp;
    var bt = temps.bed_target != null ? temps.bed_target : prev.slice_bed_temp;
    set("nozzle", temps.nozzle);
    set("nozzleTarget", nt);
    set("bed", temps.bed);
    set("bedTarget", bt);
    if ($("nozzleGauge")) $("nozzleGauge").style.width = Math.max(0, Math.min(100, ((Number(temps.nozzle) || 0) / 260) * 100)) + "%";
    if ($("bedGauge")) $("bedGauge").style.width = Math.max(0, Math.min(100, ((Number(temps.bed) || 0) / 100) * 100)) + "%";

    var ctrl = d.controls || {};
    lightOn = !!ctrl.light_on;
    $("lightLabel").textContent = lightOn ? "Luz ON" : "Luz";
    $("btnLight").className = lightOn ? "btn-sm primary" : "btn-sm ghost";
    var fanVal = ctrl.fan_pct != null ? ctrl.fan_pct : prev.slice_fan_min;
    $("fanDisplay").textContent = (fanVal != null) ? ("(" + fanVal + "%)") : "";
    if (fanVal != null) {
      var fv = Math.max(0, Math.min(100, Math.round(Number(fanVal) || 0)));
      if ($("fanSlider") && document.activeElement !== $("fanSlider") && document.activeElement !== $("inFan")) {
        $("fanSlider").value = String(fv);
        if ($("inFan")) $("inFan").value = String(fv);
      }
    }
    if (ctrl.speed_mode) {
      document.querySelectorAll("#speedGroup button").forEach(function (b) {
        b.classList.toggle("active", Number(b.getAttribute("data-speed")) === Number(ctrl.speed_mode));
      });
    }

    var p = d.print || {};
    var st = translateState(p.state, p.stage);
    set("printState", st.text);
    $("printStateBadge").className = "badge " + st.cls;

    var trackEl = $("stageTrack");
    if (trackEl) {
      var hist = Array.isArray(p.stage_history) ? p.stage_history : [];
      var items = hist.slice(-4);
      if (items.length === 0 && p.stage && p.stage.label) {
        items = [{ label: p.stage.label, cls: p.stage.cls || "warn", time: "" }];
      }
      if (items.length > 0 && (d.printing || (p.stage && p.stage.key && p.stage.key !== "printing"))) {
        trackEl.innerHTML = "";
        items.forEach(function (it, idx) {
          if (idx > 0) {
            var sep = document.createElement("span");
            sep.className = "stage-sep";
            sep.textContent = "›";
            trackEl.appendChild(sep);
          }
          var isLast = idx === items.length - 1;
          var chip = document.createElement("span");
          chip.className = "stage-chip" + (isLast ? (" active " + (it.cls || "warn")) : "");
          if (it.time) chip.title = it.time;
          if (isLast) {
            var dotEl = document.createElement("span");
            dotEl.className = "stage-chip-dot";
            chip.appendChild(dotEl);
          }
          chip.appendChild(document.createTextNode(it.label || ""));
          trackEl.appendChild(chip);
        });
        trackEl.style.display = "flex";
      } else {
        trackEl.style.display = "none";
      }
    }

    var layerText = p.layer;
    if (p.layer != null && p.total_layers) layerText = (p.layer_estimated ? "~" : "") + p.layer + " / " + p.total_layers;
    else if (p.layer === 0 && p.progress > 0) layerText = null;
    set("layer", layerText);

    set("progress", p.progress == null ? 0 : p.progress);
    var fileEl = $("file");
    fileEl.textContent = p.file || "Nenhuma impressão ativa";
    fileEl.title = p.file || "";

    var subParts = [];
    if (prev.total_time) subParts.push("Total: " + prev.total_time);
    if (prev.model_size) subParts.push(prev.model_size.replace(/,/g, " × ") + " mm");
    $("jobSubMeta").textContent = subParts.length ? subParts.join(" · ") : (d.printing ? "Em andamento" : "Pronta para imprimir");

    set("remaining", duration(p.remaining));
    set("eta", formatEta(p.remaining));
    set("jobWeight", prev.used_g ? (prev.used_g + " g") : "-");
    $("bar").style.width = (p.progress == null) ? "0%" : Math.max(0, Math.min(100, p.progress)) + "%";
    set("lastMsg", hasData ? (age(mqtt.last_message) + (mqtt.stale ? " (antigo)" : "")) : "-");

    if (d.mqtt && d.mqtt.error) showNotice(d.mqtt.error, true);
    else if (d.notice) showNotice(d.notice, !!d.notice_error);

    $("raw").textContent = d.raw && Object.keys(d.raw).length
      ? Object.keys(d.raw).map(function (k) { return "// " + k + "\\n" + d.raw[k]; }).join("\\n\\n")
      : "Nenhum dado MQTT recebido ainda.";

    $("autoNote").style.display = (printer.name && !d.monitoring) ? "block" : "none";
    if (typeof applyDashboardLang === "function") {
      applyDashboardLang(currentLang);
    }
  }

  B.onMessage(render);

  $("btnSelect").onclick = function () {
    $("picker").style.display = "block";
    $("pickerList").innerHTML = '<div class="muted">Carregando impressoras...</div>';
    B.postMessage({ type: "select_printer" });
  };
  $("btnForceRefresh").onclick = function () {
    var b = $("btnForceRefresh");
    b.disabled = true;
    showNotice("Atualizando dados da Anycubic Cloud...", false);
    B.postMessage({ type: "wb_refresh_all" });
    setTimeout(function () { b.disabled = false; }, 1500);
  };
  $("pickerClose").onclick = function () { $("picker").style.display = "none"; };
  $("btnBridgeCopy").onclick = copyBridgeKey;

  $("btnPause").onclick = function () { showControlConfirm("pause"); };
  $("btnResume").onclick = function () { showControlConfirm("resume"); };
  $("btnStopPrint").onclick = function () { showControlConfirm("stop"); };
  $("controlConfirmCancel").onclick = hideControlConfirm;
  $("controlConfirmGo").onclick = function () {
    if (!pendingControl) return;
    var action = pendingControl; hideControlConfirm();
    showNotice((action === "stop" ? "Parando" : action === "pause" ? "Pausando" : "Retomando") + " impressão...", false);
    B.postMessage({ type: action + "_print", confirm: true });
  };

  /* ---- Live Controls Wire Events ---- */
  $("btnSetNozzle").onclick = function () {
    var v = parseInt($("inNozzle").value, 10);
    if (isNaN(v)) return;
    B.postMessage({ type: "wb_set_temp", nozzle: v });
  };
  $("btnSetBed").onclick = function () {
    var v = parseInt($("inBed").value, 10);
    if (isNaN(v)) return;
    B.postMessage({ type: "wb_set_temp", bed: v });
  };
  $("inNozzle").onkeydown = function (e) { if (e.key === "Enter") $("btnSetNozzle").click(); };
  $("inBed").onkeydown = function (e) { if (e.key === "Enter") $("btnSetBed").click(); };

  document.querySelectorAll("#speedGroup button").forEach(function (btn) {
    btn.onclick = function () {
      var m = Number(btn.getAttribute("data-speed"));
      B.postMessage({ type: "wb_set_speed", mode: m });
    };
  });

  document.querySelectorAll("#fanGroup button").forEach(function (btn) {
    btn.onclick = function () {
      var pct = Number(btn.getAttribute("data-fan"));
      if ($("fanSlider")) $("fanSlider").value = String(pct);
      if ($("inFan")) $("inFan").value = String(pct);
      B.postMessage({ type: "wb_set_fan", pct: pct });
    };
  });
  if ($("fanSlider")) {
    $("fanSlider").oninput = function () {
      if ($("inFan")) $("inFan").value = $("fanSlider").value;
    };
    $("fanSlider").onchange = function () {
      var v = Math.max(0, Math.min(100, parseInt($("fanSlider").value, 10) || 0));
      if ($("inFan")) $("inFan").value = String(v);
      B.postMessage({ type: "wb_set_fan", pct: v });
    };
  }
  if ($("inFan")) {
    $("inFan").oninput = function () {
      var v = parseInt($("inFan").value, 10);
      if (!isNaN(v) && $("fanSlider")) {
        $("fanSlider").value = String(Math.max(0, Math.min(100, v)));
      }
    };
    $("inFan").onkeydown = function (e) { if (e.key === "Enter" && $("btnSetFan")) $("btnSetFan").click(); };
  }
  if ($("btnSetFan")) {
    $("btnSetFan").onclick = function () {
      var raw = $("inFan") ? $("inFan").value : ($("fanSlider") ? $("fanSlider").value : "");
      var v = parseInt(raw, 10);
      if (isNaN(v)) return;
      v = Math.max(0, Math.min(100, v));
      if ($("inFan")) $("inFan").value = String(v);
      if ($("fanSlider")) $("fanSlider").value = String(v);
      B.postMessage({ type: "wb_set_fan", pct: v });
    };
  }

  $("btnLight").onclick = function () {
    B.postMessage({ type: "wb_set_light", on: !lightOn });
  };

  document.querySelectorAll("#stepGroup button").forEach(function (btn) {
    btn.onclick = function () {
      moveStep = Number(btn.getAttribute("data-step")) || 15;
      document.querySelectorAll("#stepGroup button").forEach(function (b) { b.classList.remove("active"); });
      btn.classList.add("active");
    };
  });

  document.querySelectorAll("[data-axis]").forEach(function (btn) {
    btn.onclick = function () {
      var rawAxis = btn.getAttribute("data-axis");
      var axis = rawAxis === "all" ? "all" : Number(rawAxis);
      var dir = Number(btn.getAttribute("data-dir"));
      B.postMessage({ type: "wb_move_axis", axis: axis, move_type: dir, distance: dir === 2 ? 0 : moveStep });
    };
  });
  if ($("btnUnlockMotors")) {
    $("btnUnlockMotors").onclick = function () {
      B.postMessage({ type: "wb_unlock_motors" });
    };
  }

  (function initSwatches() {
    var box = $("colorSwatches");
    if (!box) return;
    QUICK_COLORS.forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "swatch";
      b.style.background = pair[0];
      b.title = pair[1];
      b.setAttribute("aria-label", "Cor " + pair[1]);
      b.onclick = function () {
        $("slotColorPicker").value = pair[0];
        updateModalPreview();
      };
      box.appendChild(b);
    });
  })();

  $("btnEditSlot").onclick = function () { openSlotModal(selectedSlot); };
  $("slotModalClose").onclick = closeSlotModal;
  $("slotModalCancel").onclick = closeSlotModal;
  $("slotColorPicker").oninput = updateModalPreview;
  $("slotMatSelect").onchange = updateModalPreview;
  $("btnSaveSlot").onclick = function () {
    var rgb = hexToRgb($("slotColorPicker").value);
    var mat = $("slotMatSelect").value || "PLA";
    B.postMessage({ type: "wb_set_slot", slot: selectedSlot, rgb: rgb, material: mat });
    closeSlotModal();
  };
  $("btnFeed").onclick = function () { B.postMessage({ type: "wb_extruder", action: "feed", slot: selectedSlot }); };
  $("btnRetract").onclick = function () { B.postMessage({ type: "wb_extruder", action: "retract", slot: selectedSlot }); };
  if ($("btnOpenPendingPrint")) $("btnOpenPendingPrint").onclick = function () { B.postMessage({ type: "wb_open_start_dialog" }); };
  if ($("btnCancelPendingPrint")) $("btnCancelPendingPrint").onclick = function () { B.postMessage({ type: "wb_cancel_pending_print" }); };
  if ($("btnCheckUpdate")) $("btnCheckUpdate").onclick = function () { B.postMessage({ type: "wb_check_update" }); };
  if ($("btnDismissUpdate")) $("btnDismissUpdate").onclick = function () {
    window._wbUpdateDismissed = true;
    if ($("updateBar")) $("updateBar").style.display = "none";
  };

  // Modal: Assistência de impressão
  $("btnOpenAssist").onclick = function () {
    $("swRunout").checked = lastPrefs.assist_runout !== false;
    $("swClog").checked = lastPrefs.assist_clog !== false;
    $("swAutoFeed").checked = !!lastPrefs.assist_auto_feed;
    $("swBelt").checked = lastPrefs.assist_belt !== false;
    openModal("assistModal");
  };
  $("assistModalClose").onclick = function () { closeModal("assistModal"); };
  $("assistModalCancel").onclick = function () { closeModal("assistModal"); };
  $("btnSaveAssist").onclick = function () {
    B.postMessage({
      type: "wb_set_print_prefs",
      _section: "assist",
      assist_runout: $("swRunout").checked,
      assist_clog: $("swClog").checked,
      assist_auto_feed: $("swAutoFeed").checked,
      assist_belt: $("swBelt").checked
    });
    closeModal("assistModal");
  };

  // Modal: Detecção IA
  $("btnOpenAI").onclick = function () {
    $("swAiSpaghetti").checked = !!lastPrefs.ai_spaghetti;
    $("swAiForeign").checked = !!lastPrefs.ai_foreign;
    openModal("aiModal");
  };
  $("aiModalClose").onclick = function () { closeModal("aiModal"); };
  $("aiModalCancel").onclick = function () { closeModal("aiModal"); };
  $("btnSaveAI").onclick = function () {
    B.postMessage({
      type: "wb_set_print_prefs",
      _section: "ai",
      ai_spaghetti: $("swAiSpaghetti").checked,
      ai_foreign: $("swAiForeign").checked
    });
    closeModal("aiModal");
  };

  // Modal: Calibração
  $("btnOpenCalib").onclick = function () {
    $("chkCalibPid").checked = !!lastPrefs.calib_pid;
    $("chkCalibRes").checked = !!lastPrefs.vibration_compensation;
    $("chkCalibLevel").checked = !!lastPrefs.auto_leveling;
    $("chkCalibNoise").checked = !!lastPrefs.calib_noise;
    updateCalibSummary();
    openModal("calibModal");
  };
  $("calibModalClose").onclick = function () { closeModal("calibModal"); };
  ["chkCalibPid", "chkCalibRes", "chkCalibLevel", "chkCalibNoise"].forEach(function (id) {
    $(id).onchange = updateCalibSummary;
  });
  $("btnSaveCalib").onclick = function () {
    B.postMessage({
      type: "wb_set_print_prefs",
      _section: "calib",
      calib_pid: $("chkCalibPid").checked,
      vibration_compensation: $("chkCalibRes").checked,
      auto_leveling: $("chkCalibLevel").checked,
      calib_noise: $("chkCalibNoise").checked
    });
    closeModal("calibModal");
  };

  // Modal: Placa de impressão
  $("btnOpenPlate").onclick = function () {
    pendingPlate = lastPrefs.plate_type || "Textured PEI Plate";
    if ($("chkPlateAutoLevel")) $("chkPlateAutoLevel").checked = false;
    document.querySelectorAll("#plateCards .plate-card").forEach(function (c) {
      c.classList.toggle("selected", c.getAttribute("data-plate") === pendingPlate);
    });
    openModal("plateModal");
  };
  document.querySelectorAll("#plateCards .plate-card").forEach(function (c) {
    c.onclick = function () {
      pendingPlate = c.getAttribute("data-plate");
      if ($("chkPlateAutoLevel")) {
        $("chkPlateAutoLevel").checked = (pendingPlate !== (lastPrefs.plate_type || "Textured PEI Plate"));
      }
      document.querySelectorAll("#plateCards .plate-card").forEach(function (x) {
        x.classList.toggle("selected", x === c);
      });
    };
  });
  $("plateModalClose").onclick = function () { closeModal("plateModal"); };
  $("plateModalCancel").onclick = function () { closeModal("plateModal"); };
  $("btnSavePlate").onclick = function () {
    B.postMessage({
      type: "wb_set_print_prefs",
      _section: "plate",
      plate_type: pendingPlate,
      run_auto_level: !!($("chkPlateAutoLevel") && $("chkPlateAutoLevel").checked)
    });
    closeModal("plateModal");
  };

  // Modal: Configurações do bico
  $("btnOpenNozzle").onclick = function () {
    pendingNozzleId = lastPrefs.nozzle_id || "0.4_hardened";
    pendingNozzleLabel = lastPrefs.nozzle_label || "0.4mm Aço end.";
    document.querySelectorAll("#nozzleCards .nozzle-card").forEach(function (c) {
      c.classList.toggle("selected", c.getAttribute("data-nz") === pendingNozzleId);
    });
    openModal("nozzleModal");
  };
  document.querySelectorAll("#nozzleCards .nozzle-card").forEach(function (c) {
    c.onclick = function () {
      pendingNozzleId = c.getAttribute("data-nz");
      pendingNozzleLabel = c.getAttribute("data-label");
      document.querySelectorAll("#nozzleCards .nozzle-card").forEach(function (x) {
        x.classList.toggle("selected", x === c);
      });
    };
  });
  $("nozzleModalClose").onclick = function () { closeModal("nozzleModal"); };
  $("nozzleModalCancel").onclick = function () { closeModal("nozzleModal"); };
  $("btnSaveNozzle").onclick = function () {
    B.postMessage({
      type: "wb_set_print_prefs",
      _section: "nozzle",
      nozzle_id: pendingNozzleId,
      nozzle_label: pendingNozzleLabel
    });
    closeModal("nozzleModal");
  };

  // Modal: Arquivos salvos (Impressora Local / Pendrive USB / Nuvem)
  var filesActiveTab = "local";
  var filesPendingAction = null;

  function fmtBytes(n) {
    var v = Number(n) || 0;
    if (v <= 0) return "";
    if (v >= 1024 * 1024 * 1024) return (v / (1024 * 1024 * 1024)).toFixed(2).replace(".", ",") + " GB";
    if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1).replace(".", ",") + " MB";
    if (v >= 1024) return Math.round(v / 1024) + " KB";
    return v + " B";
  }

  function fmtFileTime(ts) {
    var n = Number(ts) || 0;
    if (n <= 0) return "";
    if (n < 10000000000) n = n * 1000;
    try {
      var dt = new Date(n);
      var dd = String(dt.getDate()).padStart(2, "0");
      var mm = String(dt.getMonth() + 1).padStart(2, "0");
      var hh = String(dt.getHours()).padStart(2, "0");
      var mi = String(dt.getMinutes()).padStart(2, "0");
      return dd + "/" + mm + " " + hh + ":" + mi;
    } catch (e) { return ""; }
  }

  function fmtEstSeconds(sec) {
    var s = Number(sec) || 0;
    if (s <= 0) return "";
    var h = Math.floor(s / 3600);
    var m = Math.round((s % 3600) / 60);
    return h > 0 ? (h + "h " + m + "m") : (m + "m");
  }

  function clearFilesConfirm() {
    filesPendingAction = null;
    var bar = $("filesConfirmBar");
    if (bar) { bar.classList.remove("open", "danger"); }
  }

  function askFilesConfirm(actionType, item) {
    filesPendingAction = { action: actionType, source: filesActiveTab, item: item };
    var bar = $("filesConfirmBar");
    var txt = $("filesConfirmText");
    var go = $("btnFilesConfirmGo");
    if (!bar || !txt || !go) return;
    if (actionType === "delete") {
      bar.classList.add("danger");
      txt.innerHTML = "Excluir permanentemente <b>" + (item.name || "este arquivo").replace(/</g, "&lt;") + "</b>?";
      go.textContent = "Excluir";
      go.className = "btn-sm danger";
    } else {
      bar.classList.remove("danger");
      var prName = (lastStatus && lastStatus.printer && lastStatus.printer.name) ? lastStatus.printer.name : "impressora";
      txt.innerHTML = "Iniciar impressão de <b>" + (item.name || "este arquivo").replace(/</g, "&lt;") + "</b> em " + prName.replace(/</g, "&lt;") + "?";
      go.textContent = "Imprimir agora";
      go.className = "btn-sm primary";
    }
    bar.classList.add("open");
  }

  function requestFilesTab(src) {
    filesActiveTab = src;
    clearFilesConfirm();
    document.querySelectorAll("#filesTabGroup button").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-src") === src);
    });
    B.postMessage({ type: "wb_list_files", source: src });
    if (lastStatus) renderPrinterFiles(lastStatus);
  }

  function renderPrinterFiles(d) {
    var pf = (d && d.printer_files) ? d.printer_files : null;
    if (!pf) return;
    var summary = $("devFilesSummary");
    if (summary) {
      var lc = Array.isArray(pf.local) ? pf.local.length : 0;
      var cc = Array.isArray(pf.cloud) ? pf.cloud.length : 0;
      if (lc > 0 || cc > 0) {
        summary.textContent = lc + " local · " + cc + " nuvem";
      } else {
        summary.textContent = "Impressora · USB · Nuvem";
      }
    }

    var modal = $("filesModal");
    if (!modal || !modal.classList.contains("open")) return;

    var src = filesActiveTab;
    var rawItems = Array.isArray(pf[src]) ? pf[src] : [];
    var isLoading = !!pf[src + "_loading"];
    var errMsg = pf[src + "_error"] || "";
    var query = ($("filesSearchInput") && $("filesSearchInput").value || "").trim().toLowerCase();
    var filtered = rawItems.filter(function (it) {
      if (!query) return true;
      return String(it.name || "").toLowerCase().indexOf(query) >= 0;
    });

    var info = $("filesCountInfo");
    if (info) {
      if (src === "cloud" && pf.cloud_store && pf.cloud_store.total_bytes) {
        info.textContent = filtered.length + " arquivo(s) · " + fmtBytes(pf.cloud_store.used_bytes) + " / " + fmtBytes(pf.cloud_store.total_bytes);
      } else {
        info.textContent = isLoading ? "Carregando..." : (filtered.length + " arquivo(s)");
      }
    }

    var box = $("filesListContainer");
    if (!box) return;
    if (isLoading && !rawItems.length) {
      box.innerHTML = '<div class="files-empty">Buscando arquivos... aguarde alguns segundos.</div>';
      return;
    }
    if (errMsg && !rawItems.length) {
      box.innerHTML = '<div class="files-empty">' + errMsg.replace(/</g, "&lt;") + '</div>';
      return;
    }
    if (!filtered.length) {
      box.innerHTML = '<div class="files-empty">' + (query ? "Nenhum arquivo corresponde ao filtro." : "Nenhum arquivo encontrado aqui.") + '</div>';
      return;
    }

    var online = !!(d.printer && d.printer.online);
    var busy = !!d.printing;
    var canPrint = online && !busy;

    box.innerHTML = "";
    filtered.forEach(function (item) {
      var row = document.createElement("div");
      row.className = "file-row";

      var thumb = document.createElement("div");
      thumb.className = "file-thumb";
      var cubeSvg = '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" aria-hidden="true"><path d="M12 2L3 7v10l9 5 9-5V7l-9-5z"/><path d="M3 7l9 5 9-5"/><path d="M12 12v10"/></svg>';
      if (item.thumbnail) {
        var img = document.createElement("img");
        img.src = item.thumbnail;
        img.alt = "";
        img.loading = "lazy";
        img.onerror = function () { thumb.innerHTML = cubeSvg; };
        thumb.appendChild(img);
      } else {
        thumb.innerHTML = cubeSvg;
      }

      var meta = document.createElement("div");
      meta.className = "file-info";
      var nm = document.createElement("div");
      nm.className = "file-name";
      nm.textContent = item.name || "Sem nome";
      nm.title = item.name || "";
      var sub = document.createElement("div");
      sub.className = "file-sub";
      var parts = [];
      if (item.size) parts.push(fmtBytes(item.size));
      if (item.estimate) parts.push(fmtEstSeconds(item.estimate));
      if (item.material) parts.push(item.material);
      if (item.timestamp) parts.push(fmtFileTime(item.timestamp));
      sub.textContent = parts.join(" · ") || (src === "local" ? "Memória interna" : (src === "udisk" ? "Pendrive USB" : "Nuvem Anycubic"));
      meta.appendChild(nm);
      meta.appendChild(sub);

      var acts = document.createElement("div");
      acts.className = "file-actions";

      var btnPrint = document.createElement("button");
      btnPrint.type = "button";
      btnPrint.className = "btn-sm primary";
      btnPrint.textContent = "Imprimir";
      btnPrint.disabled = !canPrint;
      btnPrint.title = !online ? "Impressora offline" : (busy ? "Impressora já está imprimindo" : "Iniciar impressão deste arquivo");
      btnPrint.onclick = function () { askFilesConfirm("print", item); };

      var btnDel = document.createElement("button");
      btnDel.type = "button";
      btnDel.className = "btn-sm ghost";
      btnDel.textContent = "Excluir";
      btnDel.title = "Remover arquivo";
      btnDel.onclick = function () { askFilesConfirm("delete", item); };

      acts.appendChild(btnPrint);
      acts.appendChild(btnDel);

      row.appendChild(thumb);
      row.appendChild(meta);
      row.appendChild(acts);
      box.appendChild(row);
    });
  }

  if ($("btnOpenFiles")) {
    $("btnOpenFiles").onclick = function () {
      if ($("fChkLevel")) $("fChkLevel").checked = lastPrefs.auto_leveling !== false;
      if ($("fChkRes")) $("fChkRes").checked = !!lastPrefs.vibration_compensation;
      if ($("fChkTimelapse")) $("fChkTimelapse").checked = !!lastPrefs.camera_timelapse;
      if ($("fChkFlow")) $("fChkFlow").checked = !!lastPrefs.flow_calibration;
      if ($("filesSearchInput")) $("filesSearchInput").value = "";
      openModal("filesModal");
      requestFilesTab(filesActiveTab || "local");
    };
  }
  if ($("filesModalClose")) $("filesModalClose").onclick = function () { clearFilesConfirm(); closeModal("filesModal"); };
  if ($("btnFilesReload")) $("btnFilesReload").onclick = function () { requestFilesTab(filesActiveTab); };
  if ($("filesSearchInput")) {
    $("filesSearchInput").oninput = function () { if (lastStatus) renderPrinterFiles(lastStatus); };
  }
  document.querySelectorAll("#filesTabGroup button").forEach(function (b) {
    b.onclick = function () { requestFilesTab(b.getAttribute("data-src") || "local"); };
  });
  if ($("btnFilesConfirmCancel")) $("btnFilesConfirmCancel").onclick = clearFilesConfirm;
  if ($("btnFilesConfirmGo")) {
    $("btnFilesConfirmGo").onclick = function () {
      if (!filesPendingAction) return;
      var act = filesPendingAction;
      clearFilesConfirm();
      if (act.action === "delete") {
        B.postMessage({
          type: "wb_delete_saved_file",
          source: act.source,
          filename: act.item.name || "",
          file_id: act.item.id != null ? act.item.id : null,
          filepath: act.item.path || ""
        });
      } else {
        B.postMessage({
          type: "wb_print_saved_file",
          source: act.source,
          filename: act.item.name || "",
          file_id: act.item.id != null ? act.item.id : null,
          filepath: act.item.path || "",
          options: {
            auto_leveling: !!($("fChkLevel") && $("fChkLevel").checked),
            vibration_compensation: !!($("fChkRes") && $("fChkRes").checked),
            camera_timelapse: !!($("fChkTimelapse") && $("fChkTimelapse").checked),
            flow_calibration: !!($("fChkFlow") && $("fChkFlow").checked)
          }
        });
        closeModal("filesModal");
      }
    };
  }

  var skipSelectedMap = {};
  var skipHoveredObj = "";
  var lastSkipRenderKey = "";

  function _friendlyObjectName(raw) {
    var s = String(raw || "");
    var m = s.match(/^(.*?)_id_(\\d+)_copy_(\\d+)$/);
    if (m) {
      var base = m[1].replace(/_/g, " ");
      return base + " (#" + (parseInt(m[3], 10) + 1) + " · ID " + m[2] + ")";
    }
    return s;
  }

  function _updateSkipActionBtn() {
    var count = Object.keys(skipSelectedMap).filter(function (k) { return !!skipSelectedMap[k]; }).length;
    var btn = $("btnSkipSelected");
    if (!btn) return;
    btn.disabled = count === 0;
    var lbl = currentLang === "en" ? "Skip selected" : "Pular selecionadas";
    btn.textContent = count > 0 ? (lbl + " (" + count + ")") : lbl;
  }

  function _syncSkipHoverHighlight() {
    document.querySelectorAll("[data-skip-obj]").forEach(function (el) {
      var name = el.getAttribute("data-skip-obj");
      var isHover = (name === skipHoveredObj);
      var isSel = !!skipSelectedMap[name];
      var isSkip = el.getAttribute("data-skip-done") === "1";
      if (el.tagName && el.tagName.toLowerCase() === "label") {
        el.style.borderColor = isHover ? "#ff7a18" : (isSel ? "#1f7ae0" : "var(--border)");
        el.style.background = isHover ? "rgba(255, 122, 24, 0.14)" : "var(--panel)";
      } else {
        el.setAttribute("stroke", isHover ? "#ff7a18" : (isSel ? "#4da3ff" : (isSkip ? "#555a63" : "#1f7ae0")));
        el.setAttribute("stroke-width", isHover ? "2.4" : (isSel ? "2.0" : "1.1"));
        if (isHover) el.setAttribute("stroke-dasharray", "5 3");
        else el.removeAttribute("stroke-dasharray");
        el.setAttribute("fill", isSkip ? "rgba(110,115,124,0.35)" : (isHover ? "rgba(255,122,24,0.32)" : (isSel ? "rgba(31,122,224,0.45)" : "rgba(25,118,210,0.35)")));
      }
    });
  }

  function _renderSkipPlateMap(objects, skippedSet, sk) {
    var svg = $("skipPlateSvg");
    var img = $("skipPlateImg");
    var hint = $("skipPlateHint");
    if (!svg) return;
    var geom = (sk && sk.geometry) ? sk.geometry : {};
    var gObjs = geom.objects || {};
    var bed = Array.isArray(geom.bed) && geom.bed.length >= 2 ? geom.bed : [250, 250];
    var bw = Number(bed[0]) || 250;
    var bh = Number(bed[1]) || 250;
    svg.setAttribute("viewBox", "0 0 " + bw + " " + bh);
    svg.innerHTML = "";

    var hasAnyGeom = Object.keys(gObjs).length > 0;
    if (!hasAnyGeom && sk && sk.plate_img && img) {
      img.src = sk.plate_img;
      img.style.display = "block";
      svg.style.display = "none";
      if (hint) hint.textContent = currentLang === "en" ? "2D hover highlight active for OrcaSlicer uploads" : "Destaque 2D ao passar o mouse ativo para envios via OrcaSlicer";
      return;
    }
    if (img) img.style.display = "none";
    svg.style.display = "block";
    if (hint) hint.textContent = hasAnyGeom ? (currentLang === "en" ? "Hover or click a part on the plate" : "Passe o mouse ou clique na peça na mesa") : "";

    var ns = "http://www.w3.org/2000/svg";
    for (var gx = 25; gx < bw; gx += 25) {
      var lx = document.createElementNS(ns, "line");
      lx.setAttribute("x1", gx); lx.setAttribute("y1", 0); lx.setAttribute("x2", gx); lx.setAttribute("y2", bh);
      lx.setAttribute("stroke", gx % 50 === 0 ? "rgba(255,255,255,0.12)" : "rgba(255,255,255,0.05)");
      lx.setAttribute("stroke-width", "0.7");
      svg.appendChild(lx);
    }
    for (var gy = 25; gy < bh; gy += 25) {
      var ly = document.createElementNS(ns, "line");
      ly.setAttribute("x1", 0); ly.setAttribute("y1", gy); ly.setAttribute("x2", bw); ly.setAttribute("y2", gy);
      ly.setAttribute("stroke", gy % 50 === 0 ? "rgba(255,255,255,0.12)" : "rgba(255,255,255,0.05)");
      ly.setAttribute("stroke-width", "0.7");
      svg.appendChild(ly);
    }

    objects.forEach(function (objName) {
      var info = gObjs[objName];
      if (!info) return;
      var isSkipped = !!skippedSet[objName];
      var shape = null;
      if (Array.isArray(info.polygon) && info.polygon.length >= 3) {
        shape = document.createElementNS(ns, "polygon");
        var pts = info.polygon.map(function (pt) {
          return pt[0].toFixed(1) + "," + (bh - pt[1]).toFixed(1);
        }).join(" ");
        shape.setAttribute("points", pts);
      } else if (Array.isArray(info.center) && info.center.length >= 2) {
        shape = document.createElementNS(ns, "circle");
        shape.setAttribute("cx", info.center[0].toFixed(1));
        shape.setAttribute("cy", (bh - info.center[1]).toFixed(1));
        shape.setAttribute("r", "8");
      }
      if (!shape) return;
      shape.setAttribute("data-skip-obj", objName);
      shape.setAttribute("data-skip-done", isSkipped ? "1" : "0");
      shape.style.cursor = isSkipped ? "default" : "pointer";
      shape.onmouseenter = function () { skipHoveredObj = objName; _syncSkipHoverHighlight(); };
      shape.onmouseleave = function () { if (skipHoveredObj === objName) { skipHoveredObj = ""; _syncSkipHoverHighlight(); } };
      if (!isSkipped) {
        shape.onclick = function () {
          if (skipSelectedMap[objName]) delete skipSelectedMap[objName];
          else skipSelectedMap[objName] = true;
          if ($("skipConfirmBar")) $("skipConfirmBar").style.display = "none";
          renderSkipObjects(lastStatus);
        };
      }
      svg.appendChild(shape);
    });
    _syncSkipHoverHighlight();
  }

  function renderSkipObjects(d, forceRedraw) {
    var modal = $("skipObjectsModal");
    if (!modal || !modal.classList.contains("open")) return;
    var job = (d && d.job) ? d.job : {};
    var sk = job.skip || {};
    var objects = Array.isArray(sk.objects) ? sk.objects : [];
    var skipped = Array.isArray(sk.skipped) ? sk.skipped : [];
    var geomKeys = (sk.geometry && sk.geometry.objects) ? Object.keys(sk.geometry.objects).length : 0;
    var rKey = JSON.stringify([objects, skipped, !!sk.loading, sk.error || "", sk.plate_img || "", geomKeys, currentLang]);
    if (!forceRedraw && rKey === lastSkipRenderKey) {
      _updateSkipActionBtn();
      _syncSkipHoverHighlight();
      return;
    }
    lastSkipRenderKey = rKey;
    var skippedSet = {};
    skipped.forEach(function (n) { skippedSet[n] = true; delete skipSelectedMap[n]; });

    var summary = $("skipSummary");
    if (summary) {
      if (sk.loading) {
        summary.textContent = currentLang === "en" ? "Loading objects from plate..." : "Carregando peças da placa...";
      } else if (sk.error) {
        summary.textContent = sk.error;
      } else if (objects.length > 0) {
        summary.textContent = currentLang === "en"
          ? (objects.length + " object(s) on plate · " + skipped.length + " skipped")
          : (objects.length + " peça(s) na mesa · " + skipped.length + " pulada(s)");
      } else {
        summary.textContent = currentLang === "en"
          ? "No object metadata found (enable Exclude objects in OrcaSlicer)."
          : "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).";
      }
    }

    _renderSkipPlateMap(objects, skippedSet, sk);

    var listEl = $("skipObjectsList");
    if (!listEl) return;
    listEl.innerHTML = "";
    if (!objects.length) {
      var empty = document.createElement("div");
      empty.className = "muted";
      empty.style.padding = "12px";
      empty.style.textAlign = "center";
      empty.textContent = sk.loading
        ? (currentLang === "en" ? "Querying Anycubic Cloud & printer..." : "Consultando Anycubic Cloud e impressora...")
        : (currentLang === "en" ? "No skippable objects available for this job." : "Nenhuma peça disponível para pular neste trabalho.");
      listEl.appendChild(empty);
      _updateSkipActionBtn();
      return;
    }

    objects.forEach(function (objName) {
      var isSkipped = !!skippedSet[objName];
      var row = document.createElement("label");
      row.setAttribute("data-skip-obj", objName);
      row.setAttribute("data-skip-done", isSkipped ? "1" : "0");
      row.style.cssText = "display:flex; align-items:center; justify-content:space-between; gap:10px; padding:7px 9px; border-radius:6px; border:1px solid var(--border); background:var(--panel); cursor:" + (isSkipped ? "default" : "pointer") + "; opacity:" + (isSkipped ? "0.55" : "1") + "; transition:border-color .12s, background .12s;";
      row.onmouseenter = function () { skipHoveredObj = objName; _syncSkipHoverHighlight(); };
      row.onmouseleave = function () { if (skipHoveredObj === objName) { skipHoveredObj = ""; _syncSkipHoverHighlight(); } };

      var left = document.createElement("div");
      left.style.cssText = "display:flex; align-items:center; gap:8px; min-width:0; flex:1;";

      var chk = document.createElement("input");
      chk.type = "checkbox";
      chk.disabled = isSkipped;
      chk.checked = isSkipped || !!skipSelectedMap[objName];
      chk.onchange = function () {
        if (chk.checked) skipSelectedMap[objName] = true;
        else delete skipSelectedMap[objName];
        $("skipConfirmBar").style.display = "none";
        _updateSkipActionBtn();
        _syncSkipHoverHighlight();
      };

      var txtWrap = document.createElement("div");
      txtWrap.style.cssText = "min-width:0; flex:1;";
      var titleEl = document.createElement("div");
      titleEl.style.cssText = "font-size:12px; font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;";
      titleEl.textContent = _friendlyObjectName(objName);
      titleEl.title = objName;
      var subEl = document.createElement("div");
      subEl.className = "muted";
      subEl.style.cssText = "font-size:10px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;";
      subEl.textContent = objName;
      txtWrap.appendChild(titleEl);
      txtWrap.appendChild(subEl);

      left.appendChild(chk);
      left.appendChild(txtWrap);
      row.appendChild(left);

      if (isSkipped) {
        var badge = document.createElement("span");
        badge.className = "badge warn";
        badge.textContent = currentLang === "en" ? "Skipped" : "Pulada";
        row.appendChild(badge);
      }
      listEl.appendChild(row);
    });
    _updateSkipActionBtn();
    _syncSkipHoverHighlight();
  }

  function openSkipObjectsModal() {
    skipSelectedMap = {};
    skipHoveredObj = "";
    lastSkipRenderKey = "";
    if ($("skipConfirmBar")) $("skipConfirmBar").style.display = "none";
    openModal("skipObjectsModal");
    B.postMessage({ type: "wb_query_skip_objects" });
    if (lastStatus) renderSkipObjects(lastStatus, true);
  }

  if ($("btnSkipObjects")) $("btnSkipObjects").onclick = openSkipObjectsModal;
  if ($("skipModalClose")) $("skipModalClose").onclick = function () { closeModal("skipObjectsModal"); };
  if ($("skipObjectsModal")) $("skipObjectsModal").onclick = function (e) {
    if (e.target === this) closeModal("skipObjectsModal");
  };
  if ($("btnSkipRefresh")) $("btnSkipRefresh").onclick = function () {
    var b = $("btnSkipRefresh");
    if (b) {
      if (b.disabled) return;
      b.disabled = true;
      setTimeout(function () { b.disabled = false; }, 1200);
    }
    B.postMessage({ type: "wb_query_skip_objects" });
  };
  if ($("btnSkipClear")) $("btnSkipClear").onclick = function () {
    skipSelectedMap = {};
    if ($("skipConfirmBar")) $("skipConfirmBar").style.display = "none";
    if (lastStatus) renderSkipObjects(lastStatus, true);
  };
  if ($("btnSkipSelected")) $("btnSkipSelected").onclick = function () {
    var parts = Object.keys(skipSelectedMap).filter(function (k) { return !!skipSelectedMap[k]; });
    if (!parts.length) return;
    $("skipConfirmText").textContent = currentLang === "en"
      ? ("Skip " + parts.length + " selected object(s)? This cannot be undone during this print.")
      : ("Pular " + parts.length + " peça(s) selecionada(s)? Isso não pode ser desfeito nesta impressão.");
    $("skipConfirmBar").style.display = "block";
  };
  if ($("btnSkipConfirmCancel")) $("btnSkipConfirmCancel").onclick = function () {
    $("skipConfirmBar").style.display = "none";
  };
  if ($("btnSkipConfirmGo")) $("btnSkipConfirmGo").onclick = function () {
    var parts = Object.keys(skipSelectedMap).filter(function (k) { return !!skipSelectedMap[k]; });
    $("skipConfirmBar").style.display = "none";
    if (!parts.length) return;
    skipSelectedMap = {};
    B.postMessage({ type: "wb_skip_objects", parts: parts });
  };

  $("btnOpenDiag").onclick = openDiagModal;
  $("diagModalClose").onclick = closeDiagModal;

  // Language switcher (PT-BR / English)
  var currentLang = "pt";
  try {
    var savedLang = localStorage.getItem("wb_lang");
    if (savedLang === "en" || savedLang === "pt") currentLang = savedLang;
  } catch (e) {}

  var I18N_EN = {
    "Impressora": "Printer",
    "Trocar": "Switch",
    "Info do dispositivo": "Device Info",
    "Modelo": "Model",
    "Uso total": "Total usage",
    "Sinal": "Signal",
    "Placa de impressão": "Build Plate",
    "PEI Texturizada": "Textured PEI",
    "PEI Lisa": "Smooth PEI",
    "Placa Fria": "Cool Plate",
    "Bocal": "Nozzle",
    "0.4mm Aço end.": "0.4mm Hardened",
    "0.4mm Latão": "0.4mm Brass",
    "Arquivos salvos": "Saved Files",
    "Impressora · USB · Nuvem": "Printer · USB · Cloud",
    "Ponte ativa": "Bridge active",
    "Ponte offline": "Bridge offline",
    "Ponte...": "Bridge...",
    "Copiar API": "Copy API",
    "Copiado!": "Copied!",
    "Verificando conta...": "Checking account...",
    "Desconectado": "Signed out",
    "Tema": "Theme",
    "Claro": "Light",
    "Escuro": "Dark",
    "Idioma": "Language",
    "Nuvem (2 GB)": "Cloud (2 GB)",
    "Não salvar": "Don't save",
    "Salvar": "Save",
    "Diagnóstico": "Diagnostics",
    "Atualizar": "Refresh",
    "Verificando...": "Checking...",
    "Reiniciar": "Restart",
    "Câmera": "Camera",
    "Desligada": "Off",
    "Ao vivo": "Live",
    "Conectando...": "Connecting...",
    "Aguardando": "Waiting",
    "Pronta": "Ready",
    "Imprimindo": "Printing",
    "Pausada": "Paused",
    "Online": "Online",
    "Offline": "Offline",
    "Luz": "Light",
    "Luz ON": "Light ON",
    "Iniciar": "Start",
    "Reconectar": "Reconnect",
    "Parar": "Stop",
    "Pausar": "Pause",
    "Retomar": "Resume",
    "Pular peças": "Skip objects",
    "Pular peças na mesa": "Skip objects on plate",
    "Pular selecionadas": "Skip selected",
    "Atualizar": "Refresh",
    "Confirmar": "Confirm",
    "Limpar tudo": "Clear all",
    "Carregando peças da impressão...": "Loading print objects...",
    "Visualização via nuvem sem interferir na impressão ativa.": "Cloud live view without interfering with active prints.",
    "Transmissão ao vivo ativa.": "Live stream active.",
    "Gestão de materiais": "Material Management",
    "4 canais": "4 channels",
    "Em uso": "In use",
    "Na tarefa": "In job",
    "Vazio": "Empty",
    "Clique no filamento para selecionar": "Click a filament to select",
    "Editar": "Edit",
    "Mover eixo": "Move Axis",
    "Extrusor": "Extruder",
    "Pronto": "Ready",
    "Bloqueado na impressão": "Locked while printing",
    "Tarefa de impressão": "Print Task",
    "Nenhuma impressão ativa": "No active print",
    "Pronta para imprimir": "Ready to print",
    "Controles disponíveis durante impressão.": "Controls available during printing.",
    "Aguardando trabalho": "Waiting for job",
    "Camadas": "Layers",
    "Restante": "Remaining",
    "Término": "Finish",
    "Filamento": "Filament",
    "Controle de impressão": "Print Control",
    "Mesa": "Bed",
    "Definir": "Set",
    "Modo de velocidade": "Speed Mode",
    "Silencioso": "Silent",
    "Padrão": "Standard",
    "Esporte": "Sport",
    "Ventoinha": "Fan",
    "Assistência": "Assistance",
    "Detecção IA": "AI Detection",
    "Calibração": "Calibration",
    "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "Changing the build plate in Device Info enables Auto Leveling automatically.",
    "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "Pre-print calibration active for the next OrcaSlicer upload.",
    "Fechar": "Close",
    "Cancelar": "Cancel",
    "Confirmar": "Confirm",
    "Excluir": "Delete",
    "Imprimir": "Print",
    "Imprimir agora": "Print now",
    "Pendrive (USB)": "USB Drive",
    "Memória interna da impressora, USB e Nuvem Anycubic": "Printer internal memory, USB drive, and Anycubic Cloud",
    "Pré-impressão:": "Pre-print:",
    "Nivelamento": "Bed Leveling",
    "Ressonância": "Resonance",
    "Fluxo": "Flow",
    "Carregando arquivos...": "Loading files...",
    "Buscando arquivos... aguarde alguns segundos.": "Fetching files... please wait a few seconds.",
    "Nenhum arquivo encontrado aqui.": "No files found here.",
    "Nenhum arquivo corresponde ao filtro.": "No files match your filter.",
    "Memória interna": "Internal memory",
    "Pendrive USB": "USB drive",
    "Nuvem Anycubic": "Anycubic Cloud",
    "Assistência de impressão": "Print Assistance",
    "Alerta de ruptura de filamento": "Filament runout alert",
    "Alerta de entupimento de filamento": "Filament clog alert",
    "Alimentação automática (ACE Pro)": "Auto filament backup (ACE Pro)",
    "Detecção de correia / perda de passo": "Belt / step-loss detection",
    "Configurações de Detecção IA": "AI Detection Settings",
    "Detecção de espaguete (IA)": "Spaghetti detection (AI)",
    "Detecção de objeto estranho na mesa": "Foreign object detection",
    "Calibração da impressora": "Printer Calibration",
    "Nivelamento automático da mesa": "Auto bed leveling",
    "Compensação de ressonância (Input Shaping)": "Resonance compensation (Input Shaping)",
    "Calibração de fluxo": "Flow calibration",
    "Configurações da placa": "Build Plate Settings",
    "Configurações do bico": "Nozzle Settings",
    "Diagnóstico MQTT (payloads brutos)": "MQTT Diagnostics (raw payloads)",
    "Selecionar impressora da conta": "Select printer from account",
    "Login Anycubic Cloud necessário": "Anycubic Cloud login required",
    "Pronto para imprimir:": "Ready to print:",
    "Iniciar impressão": "Start Print",
    "Aquecendo mesa e bocal": "Heating bed & nozzle",
    "Nivelamento da mesa": "Bed leveling",
    "Cortando filamento": "Cutting filament",
    "Purgando bocal": "Purging nozzle",
    "Limpando bocal": "Cleaning nozzle",
    "Verificando arquivo": "Checking file",
    "Aguardando confirmação": "Waiting for confirmation",
    "Luz": "Light",
    "Luz ON": "Light ON",
    "Imprimindo": "Printing",
    "Em andamento": "In progress",
    "Pronta para imprimir": "Ready to print",
    "Câmera desligada. Clique em Iniciar para abrir o vídeo ao vivo.": "Camera is off. Click Start to open the live view.",
    "Configurações da mesa aquecida / placa": "Heated bed / build plate settings",
    "Configurações da mesa aquecida": "Heated bed settings",
    "Configurações do bico (diâmetro e material)": "Nozzle settings (diameter & material)",
    "Ligar/Desligar luz da câmera": "Toggle camera light",
    "Tela cheia": "Fullscreen",
    "Forçar atualização da Anycubic Cloud": "Force refresh from Anycubic Cloud",
    "Trocar impressora": "Switch printer",
    "Ver/Imprimir/Excluir arquivos da impressora, pendrive USB e Nuvem": "Browse, print, or delete files on printer, USB drive, and Cloud",
    "Clique para alternar entre Não salvar na nuvem (temporário, economiza cota 2 GB) e Salvar na nuvem": "Click to toggle between Don't save to cloud (temporary, saves 2 GB quota) and Save to cloud",
    "Câmera desligada. Clique em": "Camera is off. Click",
    "para abrir o vídeo ao vivo.": "to open the live view.",
    "Ao selecionar uma placa diferente da última calibrada, o": "When selecting a different build plate from the last calibrated one,",
    "será ativado automaticamente na próxima impressão.": "will be enabled automatically on the next print.",
    "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "Alerts and pauses printing when filament runs out or breaks, preventing air printing.",
    "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "Alerts and pauses printing when an abnormal nozzle clog is detected, preventing air printing.",
    "Alimentação automática": "Auto-feed backup",
    "Aplicar calibração no próximo envio": "Apply calibration on next print",
    "Aço endurecido": "Hardened steel",
    "Latão": "Brass",
    "Cores rápidas": "Quick colors",
    "Detecção de Espaguete": "Spaghetti Detection",
    "Detecção de Objetos Estranhos": "Foreign Object Detection",
    "Detecção de correia": "Belt detection",
    "Disponível quando parada": "Available when idle",
    "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 measures and compensates build plate deviations. Automatically enabled when changing the plate.",
    "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "Measures and compensates mechanical vibrations (Input Shaper) for higher accuracy and speed.",
    "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "Active motor noise calibration to reduce sound during printing.",
    "Monitora falhas de extrusão via câmera durante a impressão.": "Monitors extrusion failures via camera during printing.",
    "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "Optimizes nozzle and bed temperature control to prevent fluctuations.",
    "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "Monitors belt condition and alerts on slack, slipping, or anomalies.",
    "Home todos os eixos": "Home all axes",
    "Home todos os eixos (X, Y e Z)": "Home all axes (X, Y & Z)",
    "Home X e Y": "Home X & Y",
    "Home Z": "Home Z",
    "Mover Y+": "Move Y+",
    "Mover Y-": "Move Y-",
    "Mover X-": "Move X-",
    "Mover X+": "Move X+",
    "Subir Z": "Move Z+",
    "Descer Z": "Move Z-",
    "Recuar filamento da extrusora": "Retract filament from extruder",
    "Carregar / Extrudar canal selecionado": "Load / Extrude selected channel",
    "Editar cor e material do filamento selecionado": "Edit selected filament color & material",
    "Ajustar velocidade da ventoinha (%)": "Adjust fan speed (%)",
    "Parar impressão": "Stop print",
    "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "When filament runs out, automatically switches to another slot with the same material and color to keep printing.",
    "Reinicie o OrcaSlicer para ativar a nova versão.": "Restart OrcaSlicer to activate the new version.",
    "Verifica a mesa antes de iniciar a impressão.": "Checks the build plate before starting the print.",
    "Alternar idioma (Português / English)": "Switch language (Português / English)",
    "Atualizar status, filamentos e trabalho da nuvem agora": "Refresh cloud status, filaments, and print job now",
    "Cabeçote da extrusora": "Extruder toolhead",
    "Copiar API Key da ponte local 127.0.0.1:5766": "Copy API Key for local bridge 127.0.0.1:5766",
    "Define se os G-codes enviados ficam salvos na nuvem Anycubic (2 GB) ou se são apagados após uso": "Choose whether uploaded G-codes are kept in Anycubic Cloud (2 GB quota) or deleted after printing",
    "Movimento manual (Destravar motores)": "Manual motion (Unlock steppers)",
    "Opções aplicadas ao iniciar impressão de um arquivo salvo": "Options applied when starting a saved file print",
    "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "Browse and print saved files on printer, USB drive, or Cloud",
    "Verificar atualizações do plugin no GitHub": "Check for plugin updates on GitHub",
    "Abrindo câmera da impressora...": "Opening printer camera...",
    "Abrindo câmera...": "Opening camera...",
    "Conectando à câmera...": "Connecting to camera...",
    "Entrando no canal Agora...": "Joining Agora channel...",
    "Estabelecendo transmissão...": "Establishing stream...",
    "Conexão Agora encerrada.": "Agora connection closed.",
    "Conexão perdida. Clique em Reconectar.": "Connection lost. Click Reconnect.",
    "Câmera indisponível.": "Camera unavailable.",
    "Falha de sinalização.": "Signaling failed.",
    "Sinalização encerrada.": "Signaling closed.",
    "Não foi possível abrir o vídeo.": "Could not open video stream.",
    "Não foi possível iniciar a câmera.": "Could not start camera.",
    "Não foi possível copiar a chave.": "Could not copy key.",
    "Feche a câmera no app do celular e tente novamente.": "Close the camera in the mobile app and try again.",
    "Sem vídeo Agora. Feche a câmera no app do celular e tente novamente.": "No Agora video. Close the camera in the mobile app and try again.",
    "Sem vídeo. Verifique se a câmera não está aberta no celular.": "No video. Make sure the camera is not open in the mobile app.",
    "Faça login para controlar.": "Sign in to control.",
    "Faça login para usar a câmera.": "Sign in to use the camera.",
    "A ponte local ainda está iniciando.": "Local bridge is still starting.",
    "Alvo": "Target",
    "Em andamento": "In progress",
    "Aquecendo": "Heating",
    "Aquecendo bocal": "Heating nozzle",
    "Aquecendo mesa": "Heating bed",
    "Pré-aquecendo": "Preheating",
    "Compensando vibração": "Compensating vibration",
    "Varredura de ressonância": "Resonance sweep",
    "Limpando resíduos": "Cleaning debris",
    "Iniciando impressão": "Starting print",
    "Impressão pausada.": "Print paused.",
    "Envio concluído": "Upload complete",
    "Reservando espaço na nuvem": "Reserving cloud storage",
    "Recarga automática": "Auto refill",
    "Impressora offline": "Printer offline",
    "Impressora offline na Anycubic Cloud.": "Printer offline on Anycubic Cloud.",
    "Impressora offline na nuvem.": "Printer offline on cloud.",
    "Impressora já está imprimindo": "Printer is already printing",
    "Iniciar impressão deste arquivo": "Start printing this file",
    "Erro": "Error",
    "Ociosa": "Idle",
    "Concluída": "Completed",
    "Falhou / Parada": "Failed / Stopped",
    "Pausando...": "Pausing...",
    "Retomando...": "Resuming...",
    "Parando...": "Stopping...",
    "Baixando arquivo": "Downloading file",
    "Fatiando": "Slicing",
    "Nivelando mesa": "Leveling bed",
    "Calibrando fluxo": "Calibrating flow",
    "Secando filamento": "Drying filament",
    "Detectando objetos": "Detecting objects",
    "Resfriando mesa": "Cooling bed",
    "Resfriando bocal": "Cooling nozzle",
    "Alimentando filamento": "Feeding filament",
    "Retraindo filamento": "Retracting filament",
    "Calibrando offset Z": "Calibrating Z-offset",
    "Expondo camada": "Exposing layer",
    "Movendo filamento": "Moving filament",
    "Movendo eixos": "Moving axes",
    "Compensando eixo Z": "Z-axis compensation",
    "Calibrando": "Calibrating",
    "Preparando impressão": "Preparing print",
    "Finalizando operação de filamento...": "Finishing filament operation...",
    "Inativo": "Inactive",
    "Sem sinal": "Stale",
    "Conta Anycubic": "Anycubic Account",
    "Low-Temp / Fria": "Low-Temp / Cool Plate",
    "PEI Lisa / Transfer": "Smooth / Transfer PEI",
    "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "Start Auto Leveling after switching (uncheck if already calibrated on machine)",
    "Nenhum dado MQTT recebido ainda.": "No MQTT data received yet.",
    "Carregando impressoras...": "Loading printers...",
    "Atualizando dados da Anycubic Cloud...": "Refreshing Anycubic Cloud data...",
    "Dados atualizados da Anycubic Cloud.": "Data refreshed from Anycubic Cloud.",
    "Nenhuma impressora selecionada.": "No printer selected.",
    "Impressão cancelada antes do início.": "Print canceled before start.",
    "Impressão pendente cancelada.": "Pending print canceled.",
    "Enviando comando para iniciar impressão...": "Sending start print command...",
    "Solicitação enviada para a impressora.": "Request sent to printer.",
    "Configurações salvas.": "Settings saved.",
    "Nenhuma calibração selecionada.": "No calibration selected.",
    "Calibração programada para a próxima impressão (impressora ocupada).": "Calibration scheduled for next print (printer busy).",
    "Assistência de impressão enviada para a Kobra X.": "Print assistance sent to printer.",
    "Detecção de IA aplicada na Kobra X.": "AI detection applied to printer.",
    "Movimentação bloqueada durante impressão ativa.": "Axis motion is locked during active print.",
    "Destravamento bloqueado durante impressão ativa.": "Stepper unlock is locked during active print.",
    "Controle de extrusor bloqueado durante impressão ativa.": "Extruder control is locked during active print.",
    "Modo de velocidade só pode ser alterado durante uma impressão.": "Speed mode can only be changed during an active print.",
    "A impressora está offline na Anycubic Cloud.": "The printer is offline on Anycubic Cloud.",
    "Faça login na Anycubic Cloud primeiro.": "Sign in to Anycubic Cloud first.",
    "Nenhuma impressão ativa encontrada nesta impressora.": "No active print found on this printer.",
    "Nenhuma impressão ativa encontrada.": "No active print found.",
    "A impressão já está pausada.": "Print is already paused.",
    "A impressão não está pausada.": "Print is not paused.",
    "Pausar e retomar só funcionam quando a impressão já começou.": "Pause and resume only work after printing has started.",
    "A impressora não conseguiu listar os arquivos internos.": "The printer could not list internal files.",
    "Sem resposta da impressora via MQTT. Verifique se ela está online e tente Atualizar.": "No MQTT response from printer. Check that it is online and click Refresh.",
    "Nenhum pendrive USB respondeu (verifique se há um USB conectado na impressora).": "No USB drive responded (make sure a USB drive is plugged into the printer).",
    "Branco": "White",
    "Preto": "Black",
    "Verde": "Green",
    "Laranja": "Orange",
    "Vermelho": "Red",
    "Azul": "Blue",
    "Amarelo": "Yellow",
    "Dourado": "Gold",
    "Cinza": "Gray",
    "Rosa": "Pink",
    "Plugin atualizado!": "Plugin updated!",
    "O monitoramento inicia automaticamente com a impressora selecionada.": "Monitoring starts automatically with the selected printer.",
    "Enviando...": "Sending...",
    "Cor personalizada": "Custom color",
    "Selecionar idioma": "Select language",
    "Carregando...": "Loading...",
    "Selecione uma impressora.": "Select a printer.",
    "Trocando impressora...": "Switching printer...",
    "Remover arquivo": "Delete file",
    "Sem impressora": "No printer",
    "Falha no envio": "Send failed",
    "Ponte erro": "Bridge error",
    "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "No objects identified (enable Exclude objects in OrcaSlicer).",
    "A nuvem não retornou o ID da tarefa ativa.": "Cloud did not return the active job ID.",
    "Dados inválidos.": "Invalid data.",
    "Motores destravados para movimento manual.": "Steppers unlocked for manual motion.",
    "Cor RGB inválida.": "Invalid RGB color.",
    "Extrudindo filamento no bico...": "Extruding filament at nozzle...",
    "Recuando filamento na extrusora...": "Retracting filament at extruder...",
    "Origem de arquivos inválida.": "Invalid file source.",
    "Selecione uma impressora primeiro.": "Select a printer first.",
    "ID do arquivo na nuvem não informado.": "Cloud file ID not provided.",
    "Origem de arquivo inválida.": "Invalid file source.",
    "Nome do arquivo não informado.": "File name not provided.",
    "Faça login na Anycubic Cloud antes de iniciar uma impressão.": "Sign in to Anycubic Cloud before starting a print.",
    "Impressora não encontrada nesta conta.": "Printer not found on this account.",
    "Consulta já em andamento.": "Query already in progress.",
    "Lista de peças atualizada.": "Object list updated.",
    "Selecione pelo menos uma peça para pular.": "Select at least one object to skip.",
    "A impressora está offline na nuvem.": "The printer is offline on the cloud."
  };

  var I18N_EXTRA = {"es": {"Impressora": "Impresora", "Trocar": "Cambiar", "Informações do dispositivo": "Información del dispositivo", "Modelo": "Modelo", "Uso total": "Uso total", "Sinal": "Señal", "Placa de impressão": "Placa de impresión", "Bocal": "Boquilla", "Arquivos salvos": "Archivos guardados", "Impressora · USB · Nuvem": "Impresora · USB · Nube", "Ponte ativa": "Puente activo", "Copiar API": "Copiar API", "Tema": "Tema", "Claro": "Claro", "Escuro": "Oscuro", "Idioma": "Idioma", "Nuvem (2 GB)": "Nube (2 GB)", "Não salvar": "No guardar", "Salvar": "Guardar", "Diagnóstico": "Diagnóstico", "Atualizar": "Actualizar", "Câmera": "Cámara", "Luz": "Luz", "Luz ON": "Luz ON", "Iniciar": "Iniciar", "Reconectar": "Reconectar", "Parar": "Detener", "Câmera desligada.": "Cámara apagada.", "Ao vivo": "En vivo", "Erro": "Error", "Ociosa": "Inactiva", "Imprimindo": "Imprimiendo", "Pausada": "Pausada", "Concluída": "Completada", "Tarefa de impressão": "Tarea de impresión", "Nenhuma impressão ativa": "Sin impresión activa", "Aguardando trabalho": "Esperando trabajo", "Controles disponíveis durante impressão.": "Controles disponibles durante la impresión.", "Camadas": "Capas", "Restante": "Restante", "Término": "Fin", "Filamento": "Filamento", "Pausar": "Pausar", "Retomar": "Reanudar", "Pular peças": "Omitir piezas", "Pular selecionadas": "Omitir seleccionadas", "Pulada": "Omitida", "Controle de impressão": "Control de impresión", "Mesa": "Cama", "Definir": "Aplicar", "Modo de Velocidade": "Modo de Velocidad", "Silencioso": "Silencioso", "Padrão": "Estándar", "Esporte": "Deporte", "Ventoinha": "Ventilador", "Assistência": "Asistencia", "Detecção IA": "Detección IA", "Calibração": "Calibración", "Gestão de materiais": "Gestión de materiales", "Mover Eixos": "Mover Ejes", "Extrusora": "Extrusor", "Disponível quando parada": "Disponible cuando está detenida", "Cancelar": "Cancelar", "Fechar": "Cerrar", "PEI Texturizada": "PEI Texturizada", "Low-Temp / Fria": "Baja Temp. / Fría", "PEI Lisa / Transfer": "PEI Lisa / Alta Temp.", "Configurações da mesa aquecida": "Configuración de cama caliente", "Configurações do bico": "Configuración de boquilla", "Selecionar impressora da conta": "Seleccionar impresora", "Conectar conta Anycubic Cloud": "Conectar cuenta Anycubic Cloud", "Entrar": "Iniciar sesión", "Desconectado": "Desconectado", "Verificando conta...": "Verificando cuenta...", "Aço endurecido": "Acero endurecido", "Latão": "Latón", "Em andamento": "En progreso", "Pronta para imprimir": "Lista para imprimir", "Assistência de impressão": "Asistencia de impresión", "Detecção de IA": "Detección IA", "Detecção de espaguete": "Detección de espagueti", "Detecção de objetos estranhos": "Detección de objetos extraños", "Detecção de fim de filamento": "Detección de fin de filamento", "Detecção de entupimento": "Detección de atasco", "Alimentação automática (ACE Pro)": "Alimentación automática (ACE Pro)", "Detecção de tensão da correia": "Detección de tensión de correa", "Calibração PID": "Calibración PID", "Nivelamento da mesa": "Nivelación de cama", "Compensação de Ressonância": "Compensación de resonancia", "Calibração de Fluxo": "Calibración de flujo", "Aplicar calibração no próximo envio": "Aplicar calibración en el próximo envío", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "Iniciar Auto Leveling al cambiar (desmarcar si ya está calibrada)", "Memória interna da impressora, USB e Nuvem Anycubic": "Memoria interna, USB y Nube Anycubic", "Pendrive (USB)": "USB", "Filtrar arquivos por nome...": "Filtrar archivos por nombre...", "Cores rápidas": "Colores rápidos", "Cor personalizada": "Color personalizado", "Material": "Material", "Visualização via nuvem sem interferir na impressão ativa.": "Vista en vivo sin interferir con la impresión.", "Transmissão ao vivo ativa.": "Transmisión en vivo activa.", "Feche a câmera no app do celular e tente novamente.": "Cierra la cámara en la app móvil e intenta de nuevo.", "Carregando peças da impressão...": "Cargando piezas de la impresión...", "Nenhuma peça disponível para pular nesta impressão.": "No hay piezas disponibles para omitir.", "Iniciar impressão": "Iniciar impresión", "Pronto para imprimir:": "Listo para imprimir:", "Plugin atualizado!": "¡Plugin actualizado!", "O monitoramento inicia automaticamente com a impressora selecionada.": "El monitoreo inicia automáticamente con la impresora seleccionada.", "Enviando...": "Enviando...", "Selecionar idioma": "Seleccionar idioma", "Carregando...": "Cargando...", "Selecione uma impressora.": "Selecciona una impresora.", "Trocando impressora...": "Cambiando impresora...", "Remover arquivo": "Eliminar archivo", "Sem impressora": "Sin impresora", "Falha no envio": "Error al enviar", "Ponte erro": "Error de puente", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "Ninguna pieza identificada (activa Excluir objetos en OrcaSlicer).", "Info do dispositivo": "Info del dispositivo", "PEI Lisa": "PEI Lisa", "Placa Fria": "Placa Fría", "0.4mm Aço end.": "0.4mm Acero end.", "0.4mm Latão": "0.4mm Latón", "Ponte offline": "Puente offline", "Ponte...": "Puente...", "Copiado!": "¡Copiado!", "Verificando...": "Verificando...", "Reiniciar": "Reiniciar", "Desligada": "Apagada", "Conectando...": "Conectando...", "Aguardando": "Esperando", "Pronta": "Lista", "Online": "En línea", "Offline": "Sin conexión", "Pular peças na mesa": "Omitir piezas en cama", "Confirmar": "Confirmar", "Limpar tudo": "Limpiar todo", "4 canais": "4 canales", "Em uso": "En uso", "Na tarefa": "En tarea", "Vazio": "Vacío", "Clique no filamento para selecionar": "Clic en un filamento para seleccionar", "Editar": "Editar", "Mover eixo": "Mover ejes", "Extrusor": "Extrusor", "Pronto": "Listo", "Bloqueado na impressão": "Bloqueado al imprimir", "Modo de velocidade": "Modo de velocidad", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "Calibración previa activa para el próximo envío de OrcaSlicer.", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "Cambiar la placa en Info del dispositivo activa Auto Leveling automáticamente.", "Excluir": "Eliminar", "Imprimir": "Imprimir", "Imprimir agora": "Imprimir ahora", "Pré-impressão:": "Pre-impresión:", "Nivelamento": "Nivelación", "Ressonância": "Resonancia", "Fluxo": "Flujo", "Carregando arquivos...": "Cargando archivos...", "Buscando arquivos... aguarde alguns segundos.": "Buscando archivos... espera unos segundos.", "Nenhum arquivo encontrado aqui.": "No se encontraron archivos aquí.", "Nenhum arquivo corresponde ao filtro.": "Ningún archivo coincide con el filtro.", "Memória interna": "Memoria interna", "Pendrive USB": "Memoria USB", "Nuvem Anycubic": "Nube Anycubic", "Home todos os eixos": "Home todos los ejes", "Home todos os eixos (X, Y e Z)": "Home todos los ejes (X, Y y Z)", "Home X e Y": "Home X e Y", "Home Z": "Home Z", "Mover Y+": "Mover Y+", "Mover Y-": "Mover Y-", "Mover X-": "Mover X-", "Mover X+": "Mover X+", "Subir Z": "Subir Z", "Descer Z": "Bajar Z", "Movimento manual (Destravar motores)": "Movimiento manual (Desbloquear motores)", "Recuar filamento da extrusora": "Retraer filamento del extrusor", "Carregar / Extrudar canal selecionado": "Cargar / Extruir canal seleccionado", "Editar cor e material do filamento selecionado": "Editar color y material del filamento", "Ligar/Desligar luz da câmera": "Encender/Apagar luz de cámara", "Tela cheia": "Pantalla completa", "Forçar atualização da Anycubic Cloud": "Forzar actualización desde Anycubic Cloud", "Atualizar status, filamentos e trabalho da nuvem agora": "Actualizar estado, filamentos y trabajo ahora", "Trocar impressora": "Cambiar impresora", "Configurações da mesa aquecida / placa": "Configuración de cama / placa", "Configurações do bico (diâmetro e material)": "Configuración de boquilla (diámetro y material)", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "Ver e imprimir archivos en impresora, USB o Nube", "Copiar API Key da ponte local 127.0.0.1:5766": "Copiar API Key del puente local 127.0.0.1:5766", "Verificar atualizações do plugin no GitHub": "Buscar actualizaciones del plugin en GitHub", "Parar impressão": "Detener impresión", "Motores destravados para movimento manual.": "Motores desbloqueados para movimiento manual.", "Extrudindo filamento no bico...": "Extruyendo filamento en la boquilla...", "Recuando filamento na extrusora...": "Retrayendo filamento en el extrusor...", "Configurações salvas.": "Configuración guardada.", "Solicitação enviada para a impressora.": "Solicitud enviada a la impresora.", "Dados atualizados da Anycubic Cloud.": "Datos actualizados desde Anycubic Cloud.", "Atualizando dados da Anycubic Cloud...": "Actualizando datos de Anycubic Cloud...", "Lista de peças atualizada.": "Lista de piezas actualizada.", "Selecione pelo menos uma peça para pular.": "Selecciona al menos una pieza para omitir.", "A impressora está offline na nuvem.": "La impresora está sin conexión en la nube.", "A impressora está offline na Anycubic Cloud.": "La impresora está sin conexión en Anycubic Cloud.", "Movimentação bloqueada durante impressão ativa.": "Movimiento bloqueado durante impresión activa.", "Destravamento bloqueado durante impressão ativa.": "Desbloqueo bloqueado durante impresión activa.", "Controle de extrusor bloqueado durante impressão ativa.": "Control de extrusor bloqueado durante impresión activa.", "Modo de velocidade só pode ser alterado durante uma impressão.": "El modo de velocidad solo se puede cambiar durante una impresión.", "Branco": "Blanco", "Preto": "Negro", "Verde": "Verde", "Laranja": "Naranja", "Vermelho": "Rojo", "Azul": "Azul", "Amarelo": "Amarillo", "Dourado": "Dorado", "Cinza": "Gris", "Rosa": "Rosa", "Alvo": "Objetivo", "Aquecendo": "Calentando", "Aquecendo bocal": "Calentando boquilla", "Aquecendo mesa": "Calentando cama", "Nivelando mesa": "Nivelando cama", "Pausando...": "Pausando...", "Retomando...": "Reanudando...", "Parando...": "Deteniendo...", "Falhou / Parada": "Falló / Detenida", "Inativo": "Inactivo", "Sem sinal": "Sin señal", "Selecione uma impressora primeiro.": "Selecciona una impresora primero.", "Dados inválidos.": "Datos inválidos.", "Consulta já em andamento.": "Consulta ya en curso.", "PID Calibration": "Calibración PID", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "Optimiza el control de temperatura de la boquilla y la cama para evitar fluctuaciones.", "Resonance Compensation": "Compensación de Resonancia", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "Mide y compensa las vibraciones mecánicas (Input Shaper) para mayor precisión y velocidad.", "Auto Leveling": "Nivelación Automática", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 mide y compensa las desviaciones de la placa. Se activa automáticamente al cambiar la placa.", "Active Noise Cancellation": "Cancelación Activa de Ruido", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "Medición activa del ruido de los motores para reducir el sonido durante la impresión.", "Configurações de Detecção IA": "Configuración de Detección IA", "Detecção de Espaguete": "Detección de Espagueti", "Monitora falhas de extrusão via câmera durante a impressão.": "Monitorea fallos de extrusión mediante la cámara durante la impresión.", "Detecção de Objetos Estranhos": "Detección de Objetos Extraños", "Verifica a mesa antes de iniciar a impressão.": "Verifica la cama antes de iniciar la impresión.", "Alerta de ruptura de filamento": "Alerta de rotura de filamento", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "Alerta y pausa la impresión al detectar fin o rotura de filamento, evitando imprimir en vacío.", "Alerta de entupimento de filamento": "Alerta de atasco de filamento", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "Alerta y pausa la impresión al detectar una obstrucción anormal de la boquilla, evitando imprimir en vacío.", "Alimentação automática": "Alimentación automática", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "Cuando se acaba el filamento, cambia automáticamente a otra ranura del mismo material y color para continuar.", "Detecção de correia": "Detección de correa", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "Monitorea el estado de la correa y alerta al detectar holgura, deslizamiento o anomalías.", "Câmera desligada. Clique em": "Cámara apagada. Haz clic en", "para abrir o vídeo ao vivo.": "para abrir el video en vivo."}, "de": {"Impressora": "Drucker", "Trocar": "Wechseln", "Informações do dispositivo": "Geräteinformationen", "Modelo": "Modell", "Uso total": "Gesamtnutzung", "Sinal": "Signal", "Placa de impressão": "Druckplatte", "Bocal": "Düse", "Arquivos salvos": "Gespeicherte Dateien", "Impressora · USB · Nuvem": "Drucker · USB · Cloud", "Ponte ativa": "Bridge aktiv", "Copiar API": "API kopieren", "Tema": "Design", "Claro": "Hell", "Escuro": "Dunkel", "Idioma": "Sprache", "Nuvem (2 GB)": "Cloud (2 GB)", "Não salvar": "Nicht speichern", "Salvar": "Speichern", "Diagnóstico": "Diagnose", "Atualizar": "Aktualisieren", "Câmera": "Kamera", "Luz": "Licht", "Luz ON": "Licht AN", "Iniciar": "Starten", "Reconectar": "Neu verbinden", "Parar": "Stopp", "Câmera desligada.": "Kamera aus.", "Ao vivo": "Live", "Erro": "Fehler", "Ociosa": "Bereit", "Imprimindo": "Druckt", "Pausada": "Pausiert", "Concluída": "Fertig", "Tarefa de impressão": "Druckauftrag", "Nenhuma impressão ativa": "Kein aktiver Druck", "Aguardando trabalho": "Warte auf Auftrag", "Controles disponíveis durante impressão.": "Steuerung während des Drucks verfügbar.", "Camadas": "Schichten", "Restante": "Verbleibend", "Término": "Ende", "Filamento": "Filament", "Pausar": "Pause", "Retomar": "Fortsetzen", "Pular peças": "Objekte überspringen", "Pular selecionadas": "Auswahl überspringen", "Pulada": "Übersprungen", "Controle de impressão": "Drucksteuerung", "Mesa": "Heizbett", "Definir": "Setzen", "Modo de Velocidade": "Geschwindigkeit", "Silencioso": "Leise", "Padrão": "Standard", "Esporte": "Sport", "Ventoinha": "Lüfter", "Assistência": "Assistenz", "Detecção IA": "KI-Erkennung", "Calibração": "Kalibrierung", "Gestão de materiais": "Materialverwaltung", "Mover Eixos": "Achsen bewegen", "Extrusora": "Extruder", "Disponível quando parada": "Verfügbar im Leerlauf", "Cancelar": "Abbrechen", "Fechar": "Schließen", "PEI Texturizada": "Texturiertes PEI", "Low-Temp / Fria": "Kaltplatte", "PEI Lisa / Transfer": "Glattes PEI", "Configurações da mesa aquecida": "Heizbett-Einstellungen", "Configurações do bico": "Düsen-Einstellungen", "Selecionar impressora da conta": "Drucker auswählen", "Conectar conta Anycubic Cloud": "Anycubic Cloud verbinden", "Entrar": "Anmelden", "Desconectado": "Getrennt", "Verificando conta...": "Konto wird geprüft...", "Aço endurecido": "Gehärteter Stahl", "Latão": "Messing", "Em andamento": "Läuft", "Pronta para imprimir": "Druckbereit", "Assistência de impressão": "Druckassistenz", "Detecção de IA": "KI-Erkennung", "Detecção de espaguete": "Spaghetti-Erkennung", "Detecção de objetos estranhos": "Fremdkörper-Erkennung", "Detecção de fim de filamento": "Filamentende-Erkennung", "Detecção de entupimento": "Verstopfungs-Erkennung", "Alimentação automática (ACE Pro)": "Auto-Zufuhr (ACE Pro)", "Detecção de tensão da correia": "Riemenspannung-Erkennung", "Calibração PID": "PID-Kalibrierung", "Nivelamento da mesa": "Bettnivellierung", "Compensação de Ressonância": "Resonanzkompensation", "Calibração de Fluxo": "Flusskalibrierung", "Aplicar calibração no próximo envio": "Kalibrierung beim nächsten Druck anwenden", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "Auto-Leveling nach Wechsel starten (abwählen falls kalibriert)", "Memória interna da impressora, USB e Nuvem Anycubic": "Interner Speicher, USB und Anycubic Cloud", "Pendrive (USB)": "USB-Stick", "Filtrar arquivos por nome...": "Dateien nach Namen filtern...", "Cores rápidas": "Schnellfarben", "Cor personalizada": "Benutzerdefinierte Farbe", "Material": "Material", "Visualização via nuvem sem interferir na impressão ativa.": "Cloud-Livebild ohne Störung des aktiven Drucks.", "Transmissão ao vivo ativa.": "Livestream aktiv.", "Feche a câmera no app do celular e tente novamente.": "Kamera in der Handy-App schließen und erneut versuchen.", "Carregando peças da impressão...": "Lade Druckobjekte...", "Nenhuma peça disponível para pular nesta impressão.": "Keine überspringbaren Objekte verfügbar.", "Iniciar impressão": "Druck starten", "Pronto para imprimir:": "Bereit zum Drucken:", "Plugin atualizado!": "Plugin aktualisiert!", "O monitoramento inicia automaticamente com a impressora selecionada.": "Die Überwachung startet automatisch mit dem ausgewählten Drucker.", "Enviando...": "Wird gesendet...", "Selecionar idioma": "Sprache wählen", "Carregando...": "Wird geladen...", "Selecione uma impressora.": "Bitte einen Drucker auswählen.", "Trocando impressora...": "Drucker wird gewechselt...", "Remover arquivo": "Datei löschen", "Sem impressora": "Kein Drucker", "Falha no envio": "Senden fehlgeschlagen", "Ponte erro": "Bridge-Fehler", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "Keine Objekte erkannt (Objekte ausschließen in OrcaSlicer aktivieren).", "Info do dispositivo": "Geräteinfo", "PEI Lisa": "Glattes PEI", "Placa Fria": "Kaltplatte", "0.4mm Aço end.": "0.4mm Gehärtet", "0.4mm Latão": "0.4mm Messing", "Ponte offline": "Bridge offline", "Ponte...": "Bridge...", "Copiado!": "Kopiert!", "Verificando...": "Prüfe...", "Reiniciar": "Neustart", "Desligada": "Aus", "Conectando...": "Verbinde...", "Aguardando": "Wartet", "Pronta": "Bereit", "Online": "Online", "Offline": "Offline", "Pular peças na mesa": "Objekte auf Bett überspringen", "Confirmar": "Bestätigen", "Limpar tudo": "Alle löschen", "4 canais": "4 Kanäle", "Em uso": "In Benutzung", "Na tarefa": "Im Auftrag", "Vazio": "Leer", "Clique no filamento para selecionar": "Filament zum Auswählen anklicken", "Editar": "Bearbeiten", "Mover eixo": "Achsen bewegen", "Extrusor": "Extruder", "Pronto": "Bereit", "Bloqueado na impressão": "Während Druck gesperrt", "Modo de velocidade": "Geschwindigkeitsmodus", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "Vorab-Kalibrierung für nächsten OrcaSlicer-Upload aktiv.", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "Wechseln der Platte in Geräteinfo aktiviert Auto-Leveling automatisch.", "Excluir": "Löschen", "Imprimir": "Drucken", "Imprimir agora": "Jetzt drucken", "Pré-impressão:": "Vor dem Druck:", "Nivelamento": "Nivellierung", "Ressonância": "Resonanz", "Fluxo": "Fluss", "Carregando arquivos...": "Lade Dateien...", "Buscando arquivos... aguarde alguns segundos.": "Suche Dateien... bitte warten.", "Nenhum arquivo encontrado aqui.": "Keine Dateien gefunden.", "Nenhum arquivo corresponde ao filtro.": "Keine Datei entspricht dem Filter.", "Memória interna": "Interner Speicher", "Pendrive USB": "USB-Stick", "Nuvem Anycubic": "Anycubic Cloud", "Home todos os eixos": "Alle Achsen Home", "Home todos os eixos (X, Y e Z)": "Alle Achsen Home (X, Y & Z)", "Home X e Y": "Home X & Y", "Home Z": "Home Z", "Mover Y+": "Y+ bewegen", "Mover Y-": "Y- bewegen", "Mover X-": "X- bewegen", "Mover X+": "X+ bewegen", "Subir Z": "Z+ bewegen", "Descer Z": "Z- bewegen", "Movimento manual (Destravar motores)": "Manuelle Bewegung (Motoren entsperren)", "Recuar filamento da extrusora": "Filament zurückziehen", "Carregar / Extrudar canal selecionado": "Gewählten Kanal laden / extrudieren", "Editar cor e material do filamento selecionado": "Farbe & Material bearbeiten", "Ligar/Desligar luz da câmera": "Kameralicht ein-/ausschalten", "Tela cheia": "Vollbild", "Forçar atualização da Anycubic Cloud": "Aktualisierung aus Anycubic Cloud erzwingen", "Atualizar status, filamentos e trabalho da nuvem agora": "Status, Filamente & Druckauftrag aktualisieren", "Trocar impressora": "Drucker wechseln", "Configurações da mesa aquecida / placa": "Heizbett- / Platteneinstellungen", "Configurações do bico (diâmetro e material)": "Düseneinstellungen (Durchmesser & Material)", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "Gespeicherte Dateien auf Drucker, USB oder Cloud anzeigen", "Copiar API Key da ponte local 127.0.0.1:5766": "API-Key der lokalen Bridge 127.0.0.1:5766 kopieren", "Verificar atualizações do plugin no GitHub": "Auf Plugin-Updates auf GitHub prüfen", "Parar impressão": "Druck stoppen", "Motores destravados para movimento manual.": "Motoren für manuelle Bewegung entsperrt.", "Extrudindo filamento no bico...": "Filament wird an der Düse extrudiert...", "Recuando filamento na extrusora...": "Filament wird zurückgezogen...", "Configurações salvas.": "Einstellungen gespeichert.", "Solicitação enviada para a impressora.": "Anfrage an Drucker gesendet.", "Dados atualizados da Anycubic Cloud.": "Daten aus Anycubic Cloud aktualisiert.", "Atualizando dados da Anycubic Cloud...": "Aktualisiere Anycubic Cloud-Daten...", "Lista de peças atualizada.": "Objektliste aktualisiert.", "Selecione pelo menos uma peça para pular.": "Wähle mindestens ein Objekt zum Überspringen.", "A impressora está offline na nuvem.": "Der Drucker ist in der Cloud offline.", "A impressora está offline na Anycubic Cloud.": "Der Drucker ist in Anycubic Cloud offline.", "Movimentação bloqueada durante impressão ativa.": "Achsenbewegung während aktivem Druck gesperrt.", "Destravamento bloqueado durante impressão ativa.": "Entsperren während aktivem Druck gesperrt.", "Controle de extrusor bloqueado durante impressão ativa.": "Extrudersteuerung während aktivem Druck gesperrt.", "Modo de velocidade só pode ser alterado durante uma impressão.": "Geschwindigkeitsmodus kann nur während eines Drucks geändert werden.", "Branco": "Weiß", "Preto": "Schwarz", "Verde": "Grün", "Laranja": "Orange", "Vermelho": "Rot", "Azul": "Blau", "Amarelo": "Gelb", "Dourado": "Gold", "Cinza": "Grau", "Rosa": "Rosa", "Alvo": "Ziel", "Aquecendo": "Heizt", "Aquecendo bocal": "Düse heizt", "Aquecendo mesa": "Bett heizt", "Nivelando mesa": "Bettnivellierung", "Pausando...": "Pausiere...", "Retomando...": "Setze fort...", "Parando...": "Stoppe...", "Falhou / Parada": "Fehlgeschlagen / Gestoppt", "Inativo": "Inaktiv", "Sem sinal": "Kein Signal", "Selecione uma impressora primeiro.": "Bitte zuerst einen Drucker wählen.", "Dados inválidos.": "Ungültige Daten.", "Consulta já em andamento.": "Abfrage läuft bereits.", "PID Calibration": "PID-Kalibrierung", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "Optimiert die Temperaturregelung von Düse und Heizbett gegen Schwankungen.", "Resonance Compensation": "Resonanzkompensation", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "Misst und kompensiert mechanische Vibrationen (Input Shaper) für höhere Präzision und Geschwindigkeit.", "Auto Leveling": "Auto-Leveling", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 misst und kompensiert Abweichungen der Druckplatte. Wird beim Plattenwechsel automatisch aktiviert.", "Active Noise Cancellation": "Aktive Geräuschunterdrückung", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "Aktive Motorgeräusch-Kalibrierung zur Geräuschreduzierung während des Drucks.", "Configurações de Detecção IA": "KI-Erkennungseinstellungen", "Detecção de Espaguete": "Spaghetti-Erkennung", "Monitora falhas de extrusão via câmera durante a impressão.": "Überwacht Extrusionsfehler per Kamera während des Drucks.", "Detecção de Objetos Estranhos": "Fremdkörper-Erkennung", "Verifica a mesa antes de iniciar a impressão.": "Prüft das Heizbett vor dem Start des Drucks.", "Alerta de ruptura de filamento": "Filamentbruch-Warnung", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "Warnt und pausiert den Druck bei Filamentende oder -bruch, um Leerdruck zu vermeiden.", "Alerta de entupimento de filamento": "Verstopfungs-Warnung", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "Warnt und pausiert den Druck bei abnormaler Düsenverstopfung, um Leerdruck zu vermeiden.", "Alimentação automática": "Auto-Zufuhr Backup", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "Wechselt bei leerem Filament automatisch auf einen anderen Slot mit gleichem Material und gleicher Farbe.", "Detecção de correia": "Riemenerkennung", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "Überwacht den Riemenzustand und warnt bei Lockerung, Durchrutschen oder Anomalien.", "Câmera desligada. Clique em": "Kamera aus. Klicke auf", "para abrir o vídeo ao vivo.": "um das Live-Video zu öffnen."}, "fr": {"Impressora": "Imprimante", "Trocar": "Changer", "Informações do dispositivo": "Infos appareil", "Modelo": "Modèle", "Uso total": "Utilisation", "Sinal": "Signal", "Placa de impressão": "Plateau", "Bocal": "Buse", "Arquivos salvos": "Fichiers enregistrés", "Impressora · USB · Nuvem": "Imprimante · USB · Cloud", "Ponte ativa": "Pont actif", "Copiar API": "Copier API", "Tema": "Thème", "Claro": "Clair", "Escuro": "Sombre", "Idioma": "Langue", "Nuvem (2 GB)": "Cloud (2 Go)", "Não salvar": "Ne pas sauver", "Salvar": "Enregistrer", "Diagnóstico": "Diagnostic", "Atualizar": "Mettre à jour", "Câmera": "Caméra", "Luz": "Lumière", "Luz ON": "Lumière ON", "Iniciar": "Démarrer", "Reconectar": "Reconnecter", "Parar": "Arrêter", "Câmera desligada.": "Caméra éteinte.", "Ao vivo": "En direct", "Erro": "Erreur", "Ociosa": "Inactif", "Imprimindo": "Impression", "Pausada": "En pause", "Concluída": "Terminé", "Tarefa de impressão": "Tâche d'impression", "Nenhuma impressão ativa": "Aucune impression active", "Aguardando trabalho": "En attente", "Controles disponíveis durante impressão.": "Contrôles disponibles pendant l'impression.", "Camadas": "Couches", "Restante": "Restant", "Término": "Fin", "Filamento": "Filament", "Pausar": "Pause", "Retomar": "Reprendre", "Pular peças": "Ignorer objets", "Pular selecionadas": "Ignorer la sélection", "Pulada": "Ignoré", "Controle de impressão": "Contrôle d'impression", "Mesa": "Plateau", "Definir": "Appliquer", "Modo de Velocidade": "Vitesse", "Silencioso": "Silencieux", "Padrão": "Standard", "Esporte": "Sport", "Ventoinha": "Ventilateur", "Assistência": "Assistance", "Detecção IA": "Détection IA", "Calibração": "Calibration", "Gestão de materiais": "Gestion des filaments", "Mover Eixos": "Déplacer axes", "Extrusora": "Extrudeur", "Disponível quando parada": "Disponible à l'arrêt", "Cancelar": "Annuler", "Fechar": "Fermer", "PEI Texturizada": "PEI Texturé", "Low-Temp / Fria": "Basse Temp.", "PEI Lisa / Transfer": "PEI Lisse", "Configurações da mesa aquecida": "Paramètres du plateau", "Configurações do bico": "Paramètres de la buse", "Selecionar impressora da conta": "Choisir l'imprimante", "Conectar conta Anycubic Cloud": "Connecter Anycubic Cloud", "Entrar": "Connexion", "Desconectado": "Déconnecté", "Verificando conta...": "Vérification...", "Aço endurecido": "Acier trempé", "Latão": "Laiton", "Em andamento": "En cours", "Pronta para imprimir": "Prête à imprimer", "Assistência de impressão": "Assistance d'impression", "Detecção de IA": "Détection IA", "Detecção de espaguete": "Détection de spaghetti", "Detecção de objetos estranhos": "Détection d'objets étrangers", "Detecção de fim de filamento": "Détection fin de filament", "Detecção de entupimento": "Détection de bouchage", "Alimentação automática (ACE Pro)": "Chargement auto (ACE Pro)", "Detecção de tensão da correia": "Tension de courroie", "Calibração PID": "Calibration PID", "Nivelamento da mesa": "Nivellement du plateau", "Compensação de Ressonância": "Compensation de résonance", "Calibração de Fluxo": "Calibration du débit", "Aplicar calibração no próximo envio": "Appliquer au prochain envoi", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "Lancer Auto Leveling après changement (décocher si déjà calibré)", "Memória interna da impressora, USB e Nuvem Anycubic": "Mémoire interne, USB et Cloud Anycubic", "Pendrive (USB)": "Clé USB", "Filtrar arquivos por nome...": "Filtrer les fichiers par nom...", "Cores rápidas": "Couleurs rapides", "Cor personalizada": "Couleur personnalisée", "Material": "Matériau", "Visualização via nuvem sem interferir na impressão ativa.": "Vue cloud en direct sans perturber l'impression.", "Transmissão ao vivo ativa.": "Flux en direct actif.", "Feche a câmera no app do celular e tente novamente.": "Fermez la caméra sur l'app mobile et réessayez.", "Carregando peças da impressão...": "Chargement des objets...", "Nenhuma peça disponível para pular nesta impressão.": "Aucun objet disponible à ignorer.", "Iniciar impressão": "Démarrer l'impression", "Pronto para imprimir:": "Prêt à imprimer :", "Plugin atualizado!": "Plugin mis à jour !", "O monitoramento inicia automaticamente com a impressora selecionada.": "La surveillance démarre automatiquement avec l'imprimante sélectionnée.", "Enviando...": "Envoi en cours...", "Selecionar idioma": "Choisir la langue", "Carregando...": "Chargement...", "Selecione uma impressora.": "Sélectionnez une imprimante.", "Trocando impressora...": "Changement d'imprimante...", "Remover arquivo": "Supprimer le fichier", "Sem impressora": "Aucune imprimante", "Falha no envio": "Échec de l'envoi", "Ponte erro": "Erreur de pont", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "Aucun objet identifié (activez Exclure des objets dans OrcaSlicer).", "Info do dispositivo": "Infos appareil", "PEI Lisa": "PEI Lisse", "Placa Fria": "Plateau froid", "0.4mm Aço end.": "0.4mm Acier trempé", "0.4mm Latão": "0.4mm Laiton", "Ponte offline": "Pont hors ligne", "Ponte...": "Pont...", "Copiado!": "Copié !", "Verificando...": "Vérification...", "Reiniciar": "Redémarrer", "Desligada": "Éteinte", "Conectando...": "Connexion...", "Aguardando": "En attente", "Pronta": "Prête", "Online": "En ligne", "Offline": "Hors ligne", "Pular peças na mesa": "Ignorer objets sur plateau", "Confirmar": "Confirmer", "Limpar tudo": "Tout effacer", "4 canais": "4 canaux", "Em uso": "En cours", "Na tarefa": "Dans la tâche", "Vazio": "Vide", "Clique no filamento para selecionar": "Cliquez sur un filament pour choisir", "Editar": "Modifier", "Mover eixo": "Déplacer axes", "Extrusor": "Extrudeur", "Pronto": "Prêt", "Bloqueado na impressão": "Verrouillé en impression", "Modo de velocidade": "Mode de vitesse", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "Calibration pré-impression active pour le prochain envoi OrcaSlicer.", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "Changer le plateau dans Infos appareil active l'Auto Leveling automatiquement.", "Excluir": "Supprimer", "Imprimir": "Imprimer", "Imprimir agora": "Imprimer maintenant", "Pré-impressão:": "Pré-impression :", "Nivelamento": "Nivellement", "Ressonância": "Résonance", "Fluxo": "Débit", "Carregando arquivos...": "Chargement des fichiers...", "Buscando arquivos... aguarde alguns segundos.": "Recherche des fichiers... veuillez patienter.", "Nenhum arquivo encontrado aqui.": "Aucun fichier trouvé ici.", "Nenhum arquivo corresponde ao filtro.": "Aucun fichier ne correspond au filtre.", "Memória interna": "Mémoire interne", "Pendrive USB": "Clé USB", "Nuvem Anycubic": "Cloud Anycubic", "Home todos os eixos": "Origine tous axes", "Home todos os eixos (X, Y e Z)": "Origine tous axes (X, Y & Z)", "Home X e Y": "Origine X & Y", "Home Z": "Origine Z", "Mover Y+": "Déplacer Y+", "Mover Y-": "Déplacer Y-", "Mover X-": "Déplacer X-", "Mover X+": "Déplacer X+", "Subir Z": "Monter Z", "Descer Z": "Descendre Z", "Movimento manual (Destravar motores)": "Mouvement manuel (Déverrouiller moteurs)", "Recuar filamento da extrusora": "Rétracter le filament", "Carregar / Extrudar canal selecionado": "Charger / Extruder le canal sélectionné", "Editar cor e material do filamento selecionado": "Modifier couleur et matériau", "Ligar/Desligar luz da câmera": "Allumer/Éteindre la lumière", "Tela cheia": "Plein écran", "Forçar atualização da Anycubic Cloud": "Forcer l'actualisation Anycubic Cloud", "Atualizar status, filamentos e trabalho da nuvem agora": "Actualiser état, filaments et tâche", "Trocar impressora": "Changer d'imprimante", "Configurações da mesa aquecida / placa": "Paramètres du plateau", "Configurações do bico (diâmetro e material)": "Paramètres de buse (diamètre et matériau)", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "Voir et imprimer fichiers sur imprimante, USB ou Cloud", "Copiar API Key da ponte local 127.0.0.1:5766": "Copier la clé API du pont local 127.0.0.1:5766", "Verificar atualizações do plugin no GitHub": "Vérifier les mises à jour sur GitHub", "Parar impressão": "Arrêter l'impression", "Motores destravados para movimento manual.": "Moteurs déverrouillés pour mouvement manuel.", "Extrudindo filamento no bico...": "Extrusion du filament...", "Recuando filamento na extrusora...": "Rétraction du filament...", "Configurações salvas.": "Paramètres enregistrés.", "Solicitação enviada para a impressora.": "Demande envoyée à l'imprimante.", "Dados atualizados da Anycubic Cloud.": "Données actualisées depuis Anycubic Cloud.", "Atualizando dados da Anycubic Cloud...": "Actualisation des données Anycubic Cloud...", "Lista de peças atualizada.": "Liste des objets mise à jour.", "Selecione pelo menos uma peça para pular.": "Sélectionnez au moins un objet à ignorer.", "A impressora está offline na nuvem.": "L'imprimante est hors ligne dans le cloud.", "A impressora está offline na Anycubic Cloud.": "L'imprimante est hors ligne sur Anycubic Cloud.", "Movimentação bloqueada durante impressão ativa.": "Mouvement bloqué pendant l'impression.", "Destravamento bloqueado durante impressão ativa.": "Déverrouillage bloqué pendant l'impression.", "Controle de extrusor bloqueado durante impressão ativa.": "Contrôle d'extrudeur bloqué pendant l'impression.", "Modo de velocidade só pode ser alterado durante uma impressão.": "Le mode de vitesse ne peut être changé que pendant une impression.", "Branco": "Blanc", "Preto": "Noir", "Verde": "Vert", "Laranja": "Orange", "Vermelho": "Rouge", "Azul": "Bleu", "Amarelo": "Jaune", "Dourado": "Doré", "Cinza": "Gris", "Rosa": "Rose", "Alvo": "Cible", "Aquecendo": "Chauffe", "Aquecendo bocal": "Chauffe buse", "Aquecendo mesa": "Chauffe plateau", "Nivelando mesa": "Nivellement plateau", "Pausando...": "Mise en pause...", "Retomando...": "Reprise...", "Parando...": "Arrêt...", "Falhou / Parada": "Échec / Arrêtée", "Inativo": "Inactif", "Sem sinal": "Sans signal", "Selecione uma impressora primeiro.": "Sélectionnez d'abord une imprimante.", "Dados inválidos.": "Données invalides.", "Consulta já em andamento.": "Requête déjà en cours.", "PID Calibration": "Calibration PID", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "Optimise le contrôle de température de la buse et du plateau pour éviter les fluctuations.", "Resonance Compensation": "Compensation de Résonance", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "Mesure et compense les vibrations mécaniques (Input Shaper) pour plus de précision et de vitesse.", "Auto Leveling": "Nivellement Automatique", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 mesure et compense les écarts du plateau. Activé automatiquement lors du changement de plateau.", "Active Noise Cancellation": "Réduction Active du Bruit", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "Calibration active du bruit des moteurs pour réduire le bruit pendant l'impression.", "Configurações de Detecção IA": "Paramètres de Détection IA", "Detecção de Espaguete": "Détection de Spaghetti", "Monitora falhas de extrusão via câmera durante a impressão.": "Surveille les défauts d'extrusion par caméra pendant l'impression.", "Detecção de Objetos Estranhos": "Détection d'Objets Étrangers", "Verifica a mesa antes de iniciar a impressão.": "Vérifie le plateau avant de démarrer l'impression.", "Alerta de ruptura de filamento": "Alerte de rupture de filament", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "Alerte et met en pause l'impression en cas de fin ou rupture de filament, évitant l'impression à vide.", "Alerta de entupimento de filamento": "Alerte de bouchage de filament", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "Alerte et met en pause l'impression en cas de bouchage anormal de la buse, évitant l'impression à vide.", "Alimentação automática": "Alimentation automatique", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "Lorsque le filament est épuisé, bascule automatiquement sur un autre emplacement de même matériau et couleur.", "Detecção de correia": "Détection de courroie", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "Surveille l'état de la courroie et alerte en cas de relâchement, glissement ou anomalie.", "Câmera desligada. Clique em": "Caméra éteinte. Cliquez sur", "para abrir o vídeo ao vivo.": "pour ouvrir la vidéo en direct."}, "it": {"Impressora": "Stampante", "Trocar": "Cambia", "Informações do dispositivo": "Info dispositivo", "Modelo": "Modello", "Uso total": "Uso totale", "Sinal": "Segnale", "Placa de impressão": "Piatto di stampa", "Bocal": "Ugello", "Arquivos salvos": "File salvati", "Impressora · USB · Nuvem": "Stampante · USB · Cloud", "Ponte ativa": "Bridge attivo", "Copiar API": "Copia API", "Tema": "Tema", "Claro": "Chiaro", "Escuro": "Scuro", "Idioma": "Lingua", "Nuvem (2 GB)": "Cloud (2 GB)", "Não salvar": "Non salvare", "Salvar": "Salva", "Diagnóstico": "Diagnostica", "Atualizar": "Aggiorna", "Câmera": "Fotocamera", "Luz": "Luce", "Luz ON": "Luce ON", "Iniciar": "Avvia", "Reconectar": "Riconnetti", "Parar": "Stop", "Câmera desligada.": "Fotocamera spenta.", "Ao vivo": "Live", "Erro": "Errore", "Ociosa": "Inattiva", "Imprimindo": "In stampa", "Pausada": "In pausa", "Concluída": "Completata", "Tarefa de impressão": "Lavoro di stampa", "Nenhuma impressão ativa": "Nessuna stampa attiva", "Aguardando trabalho": "In attesa", "Controles disponíveis durante impressão.": "Controlli disponibili durante la stampa.", "Camadas": "Layer", "Restante": "Rimanente", "Término": "Fine", "Filamento": "Filamento", "Pausar": "Pausa", "Retomar": "Riprendi", "Pular peças": "Salta oggetti", "Pular selecionadas": "Salta selezionati", "Pulada": "Saltato", "Controle de impressão": "Controllo stampa", "Mesa": "Piatto", "Definir": "Imposta", "Modo de Velocidade": "Velocità", "Silencioso": "Silenzioso", "Padrão": "Standard", "Esporte": "Sport", "Ventoinha": "Ventola", "Assistência": "Assistenza", "Detecção IA": "Rilevamento IA", "Calibração": "Calibrazione", "Gestão de materiais": "Gestione materiali", "Mover Eixos": "Muovi assi", "Extrusora": "Estrusore", "Disponível quando parada": "Disponibile a riposo", "Cancelar": "Annulla", "Fechar": "Chiudi", "PEI Texturizada": "PEI Testurizzato", "Low-Temp / Fria": "Bassa Temp.", "PEI Lisa / Transfer": "PEI Liscio", "Configurações da mesa aquecida": "Impostazioni piatto", "Configurações do bico": "Impostazioni ugello", "Selecionar impressora da conta": "Seleziona stampante", "Conectar conta Anycubic Cloud": "Connetti Anycubic Cloud", "Entrar": "Accedi", "Desconectado": "Disconnesso", "Verificando conta...": "Verifica account...", "Aço endurecido": "Acciaio temprato", "Latão": "Ottone", "Em andamento": "In corso", "Pronta para imprimir": "Pronta per stampare", "Assistência de impressão": "Assistenza stampa", "Detecção de IA": "Rilevamento IA", "Detecção de espaguete": "Rilevamento spaghetti", "Detecção de objetos estranhos": "Rilevamento corpi estranei", "Detecção de fim de filamento": "Rilevamento fine filamento", "Detecção de entupimento": "Rilevamento intasamento", "Alimentação automática (ACE Pro)": "Alimentazione auto (ACE Pro)", "Detecção de tensão da correia": "Tensione cinghia", "Calibração PID": "Calibrazione PID", "Nivelamento da mesa": "Livellamento piatto", "Compensação de Ressonância": "Compensazione risonanza", "Calibração de Fluxo": "Calibrazione flusso", "Aplicar calibração no próximo envio": "Applica al prossimo invio", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "Avvia Auto Leveling dopo il cambio (deseleziona se già calibrato)", "Memória interna da impressora, USB e Nuvem Anycubic": "Memoria interna, USB e Cloud Anycubic", "Pendrive (USB)": "Chiavetta USB", "Filtrar arquivos por nome...": "Filtra file per nome...", "Cores rápidas": "Colori rapidi", "Cor personalizada": "Colore personalizzato", "Material": "Materiale", "Visualização via nuvem sem interferir na impressão ativa.": "Vista cloud live senza interferire con la stampa.", "Transmissão ao vivo ativa.": "Streaming live attivo.", "Feche a câmera no app do celular e tente novamente.": "Chiudi la fotocamera nell'app mobile e riprova.", "Carregando peças da impressão...": "Caricamento oggetti...", "Nenhuma peça disponível para pular nesta impressão.": "Nessun oggetto disponibile da saltare.", "Iniciar impressão": "Avvia stampa", "Pronto para imprimir:": "Pronto per la stampa:", "Plugin atualizado!": "Plugin aggiornato!", "O monitoramento inicia automaticamente com a impressora selecionada.": "Il monitoraggio si avvia automaticamente con la stampante selezionata.", "Enviando...": "Invio in corso...", "Selecionar idioma": "Seleziona lingua", "Carregando...": "Caricamento...", "Selecione uma impressora.": "Seleziona una stampante.", "Trocando impressora...": "Cambio stampante...", "Remover arquivo": "Elimina file", "Sem impressora": "Nessuna stampante", "Falha no envio": "Invio non riuscito", "Ponte erro": "Errore bridge", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "Nessun oggetto identificato (attiva Escludi oggetti in OrcaSlicer).", "Info do dispositivo": "Info dispositivo", "PEI Lisa": "PEI Liscio", "Placa Fria": "Piatto freddo", "0.4mm Aço end.": "0.4mm Acciaio temp.", "0.4mm Latão": "0.4mm Ottone", "Ponte offline": "Bridge offline", "Ponte...": "Bridge...", "Copiado!": "Copiato!", "Verificando...": "Verifica...", "Reiniciar": "Riavvia", "Desligada": "Spenta", "Conectando...": "Connessione...", "Aguardando": "In attesa", "Pronta": "Pronta", "Online": "Online", "Offline": "Offline", "Pular peças na mesa": "Salta oggetti sul piatto", "Confirmar": "Conferma", "Limpar tudo": "Cancella tutto", "4 canais": "4 canali", "Em uso": "In uso", "Na tarefa": "Nel lavoro", "Vazio": "Vuoto", "Clique no filamento para selecionar": "Clicca un filamento per selezionare", "Editar": "Modifica", "Mover eixo": "Muovi assi", "Extrusor": "Estrusore", "Pronto": "Pronto", "Bloqueado na impressão": "Bloccato in stampa", "Modo de velocidade": "Modalità velocità", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "Calibrazione pre-stampa attiva per il prossimo invio OrcaSlicer.", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "Cambiare il piatto in Info dispositivo attiva automaticamente l'Auto Leveling.", "Excluir": "Elimina", "Imprimir": "Stampa", "Imprimir agora": "Stampa ora", "Pré-impressão:": "Pre-stampa:", "Nivelamento": "Livellamento", "Ressonância": "Risonanza", "Fluxo": "Flusso", "Carregando arquivos...": "Caricamento file...", "Buscando arquivos... aguarde alguns segundos.": "Ricerca file... attendi qualche secondo.", "Nenhum arquivo encontrado aqui.": "Nessun file trovato qui.", "Nenhum arquivo corresponde ao filtro.": "Nessun file corrisponde al filtro.", "Memória interna": "Memoria interna", "Pendrive USB": "Chiavetta USB", "Nuvem Anycubic": "Cloud Anycubic", "Home todos os eixos": "Home tutti gli assi", "Home todos os eixos (X, Y e Z)": "Home tutti gli assi (X, Y e Z)", "Home X e Y": "Home X e Y", "Home Z": "Home Z", "Mover Y+": "Muovi Y+", "Mover Y-": "Muovi Y-", "Mover X-": "Muovi X-", "Mover X+": "Muovi X+", "Subir Z": "Alza Z", "Descer Z": "Abbassa Z", "Movimento manual (Destravar motores)": "Movimento manuale (Sblocca motori)", "Recuar filamento da extrusora": "Ritira filamento", "Carregar / Extrudar canal selecionado": "Carica / Estrudi canale selezionato", "Editar cor e material do filamento selecionado": "Modifica colore e materiale", "Ligar/Desligar luz da câmera": "Accendi/Spegni luce fotocamera", "Tela cheia": "Schermo intero", "Forçar atualização da Anycubic Cloud": "Forza aggiornamento da Anycubic Cloud", "Atualizar status, filamentos e trabalho da nuvem agora": "Aggiorna stato, filamenti e lavoro ora", "Trocar impressora": "Cambia stampante", "Configurações da mesa aquecida / placa": "Impostazioni piatto riscaldato", "Configurações do bico (diâmetro e material)": "Impostazioni ugello (diametro e materiale)", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "Vedi e stampa file su stampante, USB o Cloud", "Copiar API Key da ponte local 127.0.0.1:5766": "Copia API Key del bridge locale 127.0.0.1:5766", "Verificar atualizações do plugin no GitHub": "Controlla aggiornamenti plugin su GitHub", "Parar impressão": "Ferma stampa", "Motores destravados para movimento manual.": "Motori sbloccati per movimento manuale.", "Extrudindo filamento no bico...": "Estrusione filamento...", "Recuando filamento na extrusora...": "Ritiro filamento...", "Configurações salvas.": "Impostazioni salvate.", "Solicitação enviada para a impressora.": "Richiesta inviata alla stampante.", "Dados atualizados da Anycubic Cloud.": "Dati aggiornati da Anycubic Cloud.", "Atualizando dados da Anycubic Cloud...": "Aggiornamento dati Anycubic Cloud...", "Lista de peças atualizada.": "Elenco oggetti aggiornato.", "Selecione pelo menos uma peça para pular.": "Seleziona almeno un oggetto da saltare.", "A impressora está offline na nuvem.": "La stampante è offline nel cloud.", "A impressora está offline na Anycubic Cloud.": "La stampante è offline su Anycubic Cloud.", "Movimentação bloqueada durante impressão ativa.": "Movimento bloccato durante la stampa.", "Destravamento bloqueado durante impressão ativa.": "Sblocco bloccato durante la stampa.", "Controle de extrusor bloqueado durante impressão ativa.": "Controllo estrusore bloccato durante la stampa.", "Modo de velocidade só pode ser alterado durante uma impressão.": "La modalità velocità può essere cambiata solo durante una stampa.", "Branco": "Bianco", "Preto": "Nero", "Verde": "Verde", "Laranja": "Arancione", "Vermelho": "Rosso", "Azul": "Blu", "Amarelo": "Giallo", "Dourado": "Oro", "Cinza": "Grigio", "Rosa": "Rosa", "Alvo": "Obiettivo", "Aquecendo": "Riscaldamento", "Aquecendo bocal": "Riscaldamento ugello", "Aquecendo mesa": "Riscaldamento piatto", "Nivelando mesa": "Livellamento piatto", "Pausando...": "In pausa...", "Retomando...": "Ripresa...", "Parando...": "Arresto...", "Falhou / Parada": "Fallita / Fermata", "Inativo": "Inattivo", "Sem sinal": "Nessun segnale", "Selecione uma impressora primeiro.": "Seleziona prima una stampante.", "Dados inválidos.": "Dati non validi.", "Consulta já em andamento.": "Richiesta già in corso.", "PID Calibration": "Calibrazione PID", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "Ottimizza il controllo della temperatura di ugello e piatto per evitare fluttuazioni.", "Resonance Compensation": "Compensazione Risonanza", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "Misura e compensa le vibrazioni meccaniche (Input Shaper) per maggiore precisione e velocità.", "Auto Leveling": "Livellamento Automatico", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 misura e compensa le deviazioni del piatto. Attivato automaticamente al cambio piatto.", "Active Noise Cancellation": "Cancellazione Attiva del Rumore", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "Calibrazione attiva del rumore dei motori per ridurre il rumore durante la stampa.", "Configurações de Detecção IA": "Impostazioni Rilevamento IA", "Detecção de Espaguete": "Rilevamento Spaghetti", "Monitora falhas de extrusão via câmera durante a impressão.": "Monitora gli errori di estrusione tramite fotocamera durante la stampa.", "Detecção de Objetos Estranhos": "Rilevamento Corpi Estranei", "Verifica a mesa antes de iniciar a impressão.": "Controlla il piatto prima di avviare la stampa.", "Alerta de ruptura de filamento": "Avviso rottura filamento", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "Avvisa e mette in pausa la stampa al termine o rottura del filamento, evitando la stampa a vuoto.", "Alerta de entupimento de filamento": "Avviso intasamento filamento", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "Avvisa e mette in pausa la stampa in caso di intasamento anomalo dell'ugello, evitando la stampa a vuoto.", "Alimentação automática": "Alimentazione automatica", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "Quando il filamento finisce, passa automaticamente a un altro slot dello stesso materiale e colore.", "Detecção de correia": "Rilevamento cinghia", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "Monitora lo stato della cinghia e avvisa in caso di allentamento, slittamento o anomalie.", "Câmera desligada. Clique em": "Fotocamera spenta. Clicca su", "para abrir o vídeo ao vivo.": "per aprire il video live."}, "zh": {"Impressora": "打印机", "Trocar": "切换", "Informações do dispositivo": "设备信息", "Modelo": "型号", "Uso total": "总使用量", "Sinal": "信号", "Placa de impressão": "打印板", "Bocal": "喷嘴", "Arquivos salvos": "已保存文件", "Impressora · USB · Nuvem": "本地 · U盘 · 云端", "Ponte ativa": "桥接已启用", "Copiar API": "复制 API", "Tema": "主题", "Claro": "浅色", "Escuro": "深色", "Idioma": "语言", "Nuvem (2 GB)": "云端 (2 GB)", "Não salvar": "不保存", "Salvar": "保存", "Diagnóstico": "诊断", "Atualizar": "更新", "Câmera": "摄像头", "Luz": "灯光", "Luz ON": "灯光开", "Iniciar": "启动", "Reconectar": "重连", "Parar": "停止", "Câmera desligada.": "摄像头已关闭。", "Ao vivo": "直播中", "Erro": "错误", "Ociosa": "空闲", "Imprimindo": "打印中", "Pausada": "已暂停", "Concluída": "已完成", "Tarefa de impressão": "打印任务", "Nenhuma impressão ativa": "无活动打印", "Aguardando trabalho": "等待任务", "Controles disponíveis durante impressão.": "打印期间可用控制。", "Camadas": "层数", "Restante": "剩余时间", "Término": "预计完成", "Filamento": "耗材", "Pausar": "暂停", "Retomar": "继续", "Pular peças": "跳过对象", "Pular selecionadas": "跳过所选", "Pulada": "已跳过", "Controle de impressão": "打印控制", "Mesa": "热床", "Definir": "设置", "Modo de Velocidade": "速度模式", "Silencioso": "静音", "Padrão": "标准", "Esporte": "运动", "Ventoinha": "风扇", "Assistência": "打印辅助", "Detecção IA": "AI 检测", "Calibração": "校准", "Gestão de materiais": "耗材管理", "Mover Eixos": "移动轴", "Extrusora": "挤出机", "Disponível quando parada": "空闲时可用", "Cancelar": "取消", "Fechar": "关闭", "PEI Texturizada": "纹理 PEI 板", "Low-Temp / Fria": "低温打印板", "PEI Lisa / Transfer": "光面 PEI 板", "Configurações da mesa aquecida": "热床设置", "Configurações do bico": "喷嘴设置", "Selecionar impressora da conta": "选择打印机", "Conectar conta Anycubic Cloud": "连接 Anycubic 云账号", "Entrar": "登录", "Desconectado": "未连接", "Verificando conta...": "正在检查账号...", "Aço endurecido": "硬化钢", "Latão": "黄铜", "Em andamento": "进行中", "Pronta para imprimir": "准备就绪", "Assistência de impressão": "打印辅助", "Detecção de IA": "AI 检测", "Detecção de espaguete": "炒面检测", "Detecção de objetos estranhos": "异物检测", "Detecção de fim de filamento": "断料检测", "Detecção de entupimento": "堵头检测", "Alimentação automática (ACE Pro)": "自动续料 (ACE Pro)", "Detecção de tensão da correia": "皮带张力检测", "Calibração PID": "PID 校准", "Nivelamento da mesa": "自动调平", "Compensação de Ressonância": "共振补偿", "Calibração de Fluxo": "流量校准", "Aplicar calibração no próximo envio": "下次发送时应用校准", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "更换后启动自动调平（若已校准可取消勾选）", "Memória interna da impressora, USB e Nuvem Anycubic": "打印机存储、U盘与 Anycubic 云端", "Pendrive (USB)": "U盘 (USB)", "Filtrar arquivos por nome...": "按名称筛选文件...", "Cores rápidas": "快速选色", "Cor personalizada": "自定义颜色", "Material": "材质", "Visualização via nuvem sem interferir na impressão ativa.": "云端实时预览，不干扰当前打印。", "Transmissão ao vivo ativa.": "实时画面已连接。", "Feche a câmera no app do celular e tente novamente.": "请关闭手机 App 中的摄像头后重试。", "Carregando peças da impressão...": "正在加载打印对象...", "Nenhuma peça disponível para pular nesta impressão.": "当前任务没有可跳过的对象。", "Iniciar impressão": "开始打印", "Pronto para imprimir:": "准备打印：", "Plugin atualizado!": "插件已更新！", "O monitoramento inicia automaticamente com a impressora selecionada.": "监控将随所选打印机自动启动。", "Enviando...": "发送中...", "Selecionar idioma": "选择语言", "Carregando...": "加载中...", "Selecione uma impressora.": "请选择一台打印机。", "Trocando impressora...": "正在切换打印机...", "Remover arquivo": "删除文件", "Sem impressora": "无打印机", "Falha no envio": "发送失败", "Ponte erro": "桥接错误", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "未识别到对象（请在 OrcaSlicer 中启用排除对象）。", "Info do dispositivo": "设备信息", "PEI Lisa": "光面 PEI", "Placa Fria": "低温板", "0.4mm Aço end.": "0.4mm 硬化钢", "0.4mm Latão": "0.4mm 黄铜", "Ponte offline": "桥接离线", "Ponte...": "桥接中...", "Copiado!": "已复制！", "Verificando...": "检查中...", "Reiniciar": "重启", "Desligada": "已关闭", "Conectando...": "连接中...", "Aguardando": "等待中", "Pronta": "就绪", "Online": "在线", "Offline": "离线", "Pular peças na mesa": "跳过热床上的对象", "Confirmar": "确认", "Limpar tudo": "全部清除", "4 canais": "4 通道", "Em uso": "使用中", "Na tarefa": "任务中", "Vazio": "空", "Clique no filamento para selecionar": "点击耗材以选择", "Editar": "编辑", "Mover eixo": "移动轴", "Extrusor": "挤出机", "Pronto": "就绪", "Bloqueado na impressão": "打印时已锁定", "Modo de velocidade": "速度模式", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "下次 OrcaSlicer 上传时将启用打印前校准。", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "在设备信息中更换打印板会自动启用自动调平。", "Excluir": "删除", "Imprimir": "打印", "Imprimir agora": "立即打印", "Pré-impressão:": "打印前：", "Nivelamento": "调平", "Ressonância": "共振", "Fluxo": "流量", "Carregando arquivos...": "正在加载文件...", "Buscando arquivos... aguarde alguns segundos.": "正在获取文件...请稍候。", "Nenhum arquivo encontrado aqui.": "此处未找到文件。", "Nenhum arquivo corresponde ao filtro.": "没有符合筛选条件的文件。", "Memória interna": "内部存储", "Pendrive USB": "U盘", "Nuvem Anycubic": "Anycubic 云端", "Home todos os eixos": "全部轴回零", "Home todos os eixos (X, Y e Z)": "全部轴回零 (X, Y, Z)", "Home X e Y": "X/Y 轴回零", "Home Z": "Z 轴回零", "Mover Y+": "移动 Y+", "Mover Y-": "移动 Y-", "Mover X-": "移动 X-", "Mover X+": "移动 X+", "Subir Z": "上升 Z", "Descer Z": "下降 Z", "Movimento manual (Destravar motores)": "手动移动（解锁电机）", "Recuar filamento da extrusora": "退回耗材", "Carregar / Extrudar canal selecionado": "加载/挤出所选通道", "Editar cor e material do filamento selecionado": "编辑所选耗材颜色和材质", "Ligar/Desligar luz da câmera": "开关摄像头灯光", "Tela cheia": "全屏", "Forçar atualização da Anycubic Cloud": "强制从 Anycubic 云端刷新", "Atualizar status, filamentos e trabalho da nuvem agora": "立即刷新云端状态、耗材和任务", "Trocar impressora": "切换打印机", "Configurações da mesa aquecida / placa": "热床/打印板设置", "Configurações do bico (diâmetro e material)": "喷嘴设置（直径与材质）", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "浏览并打印打印机、U盘或云端文件", "Copiar API Key da ponte local 127.0.0.1:5766": "复制本地桥接 127.0.0.1:5766 的 API 密钥", "Verificar atualizações do plugin no GitHub": "在 GitHub 检查插件更新", "Parar impressão": "停止打印", "Motores destravados para movimento manual.": "电机已解锁，可手动移动。", "Extrudindo filamento no bico...": "正在喷嘴挤出耗材...", "Recuando filamento na extrusora...": "正在退回耗材...", "Configurações salvas.": "设置已保存。", "Solicitação enviada para a impressora.": "请求已发送至打印机。", "Dados atualizados da Anycubic Cloud.": "已从 Anycubic 云端刷新数据。", "Atualizando dados da Anycubic Cloud...": "正在刷新 Anycubic 云端数据...", "Lista de peças atualizada.": "对象列表已更新。", "Selecione pelo menos uma peça para pular.": "请至少选择一个要跳过的对象。", "A impressora está offline na nuvem.": "打印机在云端离线。", "A impressora está offline na Anycubic Cloud.": "打印机在 Anycubic 云端离线。", "Movimentação bloqueada durante impressão ativa.": "打印期间已锁定轴移动。", "Destravamento bloqueado durante impressão ativa.": "打印期间已锁定电机解锁。", "Controle de extrusor bloqueado durante impressão ativa.": "打印期间已锁定挤出机控制。", "Modo de velocidade só pode ser alterado durante uma impressão.": "仅可在打印期间更改速度模式。", "Branco": "白色", "Preto": "黑色", "Verde": "绿色", "Laranja": "橙色", "Vermelho": "红色", "Azul": "蓝色", "Amarelo": "黄色", "Dourado": "金色", "Cinza": "灰色", "Rosa": "粉色", "Alvo": "目标", "Aquecendo": "加热中", "Aquecendo bocal": "正在加热喷嘴", "Aquecendo mesa": "正在加热热床", "Nivelando mesa": "正在自动调平", "Pausando...": "正在暂停...", "Retomando...": "正在继续...", "Parando...": "正在停止...", "Falhou / Parada": "失败 / 已停止", "Inativo": "未激活", "Sem sinal": "无信号", "Selecione uma impressora primeiro.": "请先选择一台打印机。", "Dados inválidos.": "数据无效。", "Consulta já em andamento.": "查询已在进行中。", "PID Calibration": "PID 校准", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "优化喷嘴和热床的温度控制，防止温度波动。", "Resonance Compensation": "共振补偿", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "测量并补偿机械振动（输入整形），提高打印精度和速度。", "Auto Leveling": "自动调平", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 测量并补偿打印板偏差。更换打印板时自动启用。", "Active Noise Cancellation": "主动降噪", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "主动校准电机噪音，降低打印时的运行声音。", "Configurações de Detecção IA": "AI 检测设置", "Detecção de Espaguete": "炒面检测", "Monitora falhas de extrusão via câmera durante a impressão.": "打印期间通过摄像头监测挤出故障。", "Detecção de Objetos Estranhos": "异物检测", "Verifica a mesa antes de iniciar a impressão.": "开始打印前检查打印板。", "Alerta de ruptura de filamento": "断料警报", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "检测到缺料或断料时发出警报并暂停打印，防止空打。", "Alerta de entupimento de filamento": "堵头警报", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "检测到喷嘴异常堵塞时发出警报并暂停打印，防止空打。", "Alimentação automática": "自动续料", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "耗材用完时自动切换至同材质同颜色的另一料槽继续打印。", "Detecção de correia": "皮带检测", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "监测皮带状态，检测到松动、打滑或异常时发出警报。", "Câmera desligada. Clique em": "摄像头已关闭。点击", "para abrir o vídeo ao vivo.": "打开实时视频。"}, "ru": {"Impressora": "Принтер", "Trocar": "Сменить", "Informações do dispositivo": "О устройстве", "Modelo": "Модель", "Uso total": "Наработка", "Sinal": "Сигнал", "Placa de impressão": "Пластина", "Bocal": "Сопло", "Arquivos salvos": "Файлы", "Impressora · USB · Nuvem": "Принтер · USB · Облако", "Ponte ativa": "Мост активен", "Copiar API": "Копир. API", "Tema": "Тема", "Claro": "Светлая", "Escuro": "Тёмная", "Idioma": "Язык", "Nuvem (2 GB)": "Облако (2 ГБ)", "Não salvar": "Не сохранять", "Salvar": "Сохранить", "Diagnóstico": "Диагностика", "Atualizar": "Обновить", "Câmera": "Камера", "Luz": "Свет", "Luz ON": "Свет ВКЛ", "Iniciar": "Старт", "Reconectar": "Переподкл.", "Parar": "Стоп", "Câmera desligada.": "Камера выключена.", "Ao vivo": "В эфире", "Erro": "Ошибка", "Ociosa": "Ожидание", "Imprimindo": "Печать", "Pausada": "Пауза", "Concluída": "Готово", "Tarefa de impressão": "Задание печати", "Nenhuma impressão ativa": "Нет активной печати", "Aguardando trabalho": "Ожидание задания", "Controles disponíveis durante impressão.": "Управление доступно во время печати.", "Camadas": "Слои", "Restante": "Осталось", "Término": "Окончание", "Filamento": "Филамент", "Pausar": "Пауза", "Retomar": "Продолжить", "Pular peças": "Пропустить детали", "Pular selecionadas": "Пропустить выбранные", "Pulada": "Пропущено", "Controle de impressão": "Управление печатью", "Mesa": "Стол", "Definir": "Задать", "Modo de Velocidade": "Скорость", "Silencioso": "Тихий", "Padrão": "Стандарт", "Esporte": "Спорт", "Ventoinha": "Обдув", "Assistência": "Помощь", "Detecção IA": "ИИ-контроль", "Calibração": "Калибровка", "Gestão de materiais": "Управление филаментом", "Mover Eixos": "Оси", "Extrusora": "Экструдер", "Disponível quando parada": "Доступно в простое", "Cancelar": "Отмена", "Fechar": "Закрыть", "PEI Texturizada": "Текстурированный PEI", "Low-Temp / Fria": "Холодный стол", "PEI Lisa / Transfer": "Гладкий PEI", "Configurações da mesa aquecida": "Настройки стола", "Configurações do bico": "Настройки сопла", "Selecionar impressora da conta": "Выбрать принтер", "Conectar conta Anycubic Cloud": "Войти в Anycubic Cloud", "Entrar": "Войти", "Desconectado": "Отключён", "Verificando conta...": "Проверка аккаунта...", "Aço endurecido": "Закалённая сталь", "Latão": "Латунь", "Em andamento": "В процессе", "Pronta para imprimir": "Готов к печати", "Assistência de impressão": "Помощь при печати", "Detecção de IA": "ИИ-контроль", "Detecção de espaguete": "Обнаружение спагетти", "Detecção de objetos estranhos": "Посторонние предметы", "Detecção de fim de filamento": "Датчик окончания филамента", "Detecção de entupimento": "Обнаружение засора", "Alimentação automática (ACE Pro)": "Автоподача (ACE Pro)", "Detecção de tensão da correia": "Натяжение ремня", "Calibração PID": "Калибровка PID", "Nivelamento da mesa": "Автоуровень стола", "Compensação de Ressonância": "Компенсация резонанса", "Calibração de Fluxo": "Калибровка потока", "Aplicar calibração no próximo envio": "Применить при следующей печати", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "Запустить автоуровень после смены (снимите, если уже откалибровано)", "Memória interna da impressora, USB e Nuvem Anycubic": "Внутренняя память, USB и облако Anycubic", "Pendrive (USB)": "USB-флешка", "Filtrar arquivos por nome...": "Фильтр файлов по имени...", "Cores rápidas": "Быстрые цвета", "Cor personalizada": "Свой цвет", "Material": "Материал", "Visualização via nuvem sem interferir na impressão ativa.": "Облачное видео без влияния на печать.", "Transmissão ao vivo ativa.": "Прямая трансляция активна.", "Feche a câmera no app do celular e tente novamente.": "Закройте камеру в мобильном приложении и повторите.", "Carregando peças da impressão...": "Загрузка объектов печати...", "Nenhuma peça disponível para pular nesta impressão.": "Нет объектов для пропуска.", "Iniciar impressão": "Начать печать", "Pronto para imprimir:": "Готово к печати:", "Plugin atualizado!": "Плагин обновлён!", "O monitoramento inicia automaticamente com a impressora selecionada.": "Мониторинг запускается автоматически для выбранного принтера.", "Enviando...": "Отправка...", "Selecionar idioma": "Выбрать язык", "Carregando...": "Загрузка...", "Selecione uma impressora.": "Выберите принтер.", "Trocando impressora...": "Переключение принтера...", "Remover arquivo": "Удалить файл", "Sem impressora": "Нет принтера", "Falha no envio": "Ошибка отправки", "Ponte erro": "Ошибка моста", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "Объекты не найдены (включите Исключение объектов в OrcaSlicer).", "Info do dispositivo": "О устройстве", "PEI Lisa": "Гладкий PEI", "Placa Fria": "Холодный стол", "0.4mm Aço end.": "0.4мм Закал. сталь", "0.4mm Latão": "0.4мм Латунь", "Ponte offline": "Мост офлайн", "Ponte...": "Мост...", "Copiado!": "Скопировано!", "Verificando...": "Проверка...", "Reiniciar": "Перезапуск", "Desligada": "Выкл", "Conectando...": "Подключение...", "Aguardando": "Ожидание", "Pronta": "Готов", "Online": "Онлайн", "Offline": "Офлайн", "Pular peças na mesa": "Пропустить детали на столе", "Confirmar": "Подтвердить", "Limpar tudo": "Очистить всё", "4 canais": "4 канала", "Em uso": "Используется", "Na tarefa": "В задании", "Vazio": "Пусто", "Clique no filamento para selecionar": "Нажмите на филамент для выбора", "Editar": "Изменить", "Mover eixo": "Движение осей", "Extrusor": "Экструдер", "Pronto": "Готово", "Bloqueado na impressão": "Заблокировано при печати", "Modo de velocidade": "Режим скорости", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "Предварительная калибровка активна для следующей отправки из OrcaSlicer.", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "Смена пластины в «О устройстве» автоматически включает автоуровень.", "Excluir": "Удалить", "Imprimir": "Печать", "Imprimir agora": "Печатать сейчас", "Pré-impressão:": "Перед печатью:", "Nivelamento": "Автоуровень", "Ressonância": "Резонанс", "Fluxo": "Поток", "Carregando arquivos...": "Загрузка файлов...", "Buscando arquivos... aguarde alguns segundos.": "Поиск файлов... подождите несколько секунд.", "Nenhum arquivo encontrado aqui.": "Файлы не найдены.", "Nenhum arquivo corresponde ao filtro.": "Нет файлов, соответствующих фильтру.", "Memória interna": "Внутренняя память", "Pendrive USB": "USB-флешка", "Nuvem Anycubic": "Облако Anycubic", "Home todos os eixos": "Домой все оси", "Home todos os eixos (X, Y e Z)": "Домой все оси (X, Y и Z)", "Home X e Y": "Домой X и Y", "Home Z": "Домой Z", "Mover Y+": "Двигать Y+", "Mover Y-": "Двигать Y-", "Mover X-": "Двигать X-", "Mover X+": "Двигать X+", "Subir Z": "Поднять Z", "Descer Z": "Опустить Z", "Movimento manual (Destravar motores)": "Ручное движение (Разблокировать моторы)", "Recuar filamento da extrusora": "Извлечь филамент", "Carregar / Extrudar canal selecionado": "Загрузить / выдавить выбранный канал", "Editar cor e material do filamento selecionado": "Изменить цвет и материал филамента", "Ligar/Desligar luz da câmera": "Вкл/Выкл свет камеры", "Tela cheia": "Полный экран", "Forçar atualização da Anycubic Cloud": "Принудительно обновить из Anycubic Cloud", "Atualizar status, filamentos e trabalho da nuvem agora": "Обновить статус, филаменты и задание", "Trocar impressora": "Сменить принтер", "Configurações da mesa aquecida / placa": "Настройки стола / пластины", "Configurações do bico (diâmetro e material)": "Настройки сопла (диаметр и материал)", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "Просмотр и печать файлов с принтера, USB или облака", "Copiar API Key da ponte local 127.0.0.1:5766": "Копировать API-ключ локального моста 127.0.0.1:5766", "Verificar atualizações do plugin no GitHub": "Проверить обновления плагина на GitHub", "Parar impressão": "Остановить печать", "Motores destravados para movimento manual.": "Моторы разблокированы для ручного перемещения.", "Extrudindo filamento no bico...": "Выдавливание филамента...", "Recuando filamento na extrusora...": "Извлечение филамента...", "Configurações salvas.": "Настройки сохранены.", "Solicitação enviada para a impressora.": "Запрос отправлен на принтер.", "Dados atualizados da Anycubic Cloud.": "Данные обновлены из Anycubic Cloud.", "Atualizando dados da Anycubic Cloud...": "Обновление данных Anycubic Cloud...", "Lista de peças atualizada.": "Список объектов обновлён.", "Selecione pelo menos uma peça para pular.": "Выберите хотя бы один объект для пропуска.", "A impressora está offline na nuvem.": "Принтер офлайн в облаке.", "A impressora está offline na Anycubic Cloud.": "Принтер офлайн в Anycubic Cloud.", "Movimentação bloqueada durante impressão ativa.": "Движение осей заблокировано во время печати.", "Destravamento bloqueado durante impressão ativa.": "Разблокировка моторов заблокирована во время печати.", "Controle de extrusor bloqueado durante impressão ativa.": "Управление экструдером заблокировано во время печати.", "Modo de velocidade só pode ser alterado durante uma impressão.": "Режим скорости можно менять только во время печати.", "Branco": "Белый", "Preto": "Чёрный", "Verde": "Зелёный", "Laranja": "Оранжевый", "Vermelho": "Красный", "Azul": "Синий", "Amarelo": "Жёлтый", "Dourado": "Золотой", "Cinza": "Серый", "Rosa": "Розовый", "Alvo": "Цель", "Aquecendo": "Нагрев", "Aquecendo bocal": "Нагрев сопла", "Aquecendo mesa": "Нагрев стола", "Nivelando mesa": "Выравнивание стола", "Pausando...": "Пауза...", "Retomando...": "Возобновление...", "Parando...": "Остановка...", "Falhou / Parada": "Ошибка / Остановлено", "Inativo": "Неактивно", "Sem sinal": "Нет сигнала", "Selecione uma impressora primeiro.": "Сначала выберите принтер.", "Dados inválidos.": "Неверные данные.", "Consulta já em andamento.": "Запрос уже выполняется.", "PID Calibration": "Калибровка PID", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "Оптимизирует контроль температуры сопла и стола для устранения колебаний.", "Resonance Compensation": "Компенсация резонанса", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "Измеряет и компенсирует механические вибрации (Input Shaper) для большей точности и скорости.", "Auto Leveling": "Автовыравнивание", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 измеряет и компенсирует неровности стола. Включается автоматически при смене пластины.", "Active Noise Cancellation": "Активное шумоподавление", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "Активная калибровка шума двигателей для снижения шума во время печати.", "Configurações de Detecção IA": "Настройки ИИ-контроля", "Detecção de Espaguete": "Обнаружение спагетти", "Monitora falhas de extrusão via câmera durante a impressão.": "Отслеживает ошибки экструзии через камеру во время печати.", "Detecção de Objetos Estranhos": "Обнаружение посторонних предметов", "Verifica a mesa antes de iniciar a impressão.": "Проверяет стол перед началом печати.", "Alerta de ruptura de filamento": "Оповещение об обрыве филамента", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "Предупреждает и приостанавливает печать при окончании или обрыве филамента.", "Alerta de entupimento de filamento": "Оповещение о засоре филамента", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "Предупреждает и приостанавливает печать при аномальном засоре сопла.", "Alimentação automática": "Автоподача (резерв)", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "Когда филамент заканчивается, автоматически переключается на другой слот с тем же материалом и цветом.", "Detecção de correia": "Контроль ремня", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "Контролирует состояние ремня и предупреждает о провисании, проскальзывании или аномалиях.", "Câmera desligada. Clique em": "Камера выключена. Нажмите", "para abrir o vídeo ao vivo.": "чтобы открыть прямой эфир."}, "ja": {"Impressora": "プリンター", "Trocar": "切替", "Informações do dispositivo": "デバイス情報", "Modelo": "モデル", "Uso total": "総使用量", "Sinal": "信号", "Placa de impressão": "ビルドプレート", "Bocal": "ノズル", "Arquivos salvos": "保存ファイル", "Impressora · USB · Nuvem": "本体 · USB · クラウド", "Ponte ativa": "ブリッジ有効", "Copiar API": "APIコピー", "Tema": "テーマ", "Claro": "ライト", "Escuro": "ダーク", "Idioma": "言語", "Nuvem (2 GB)": "クラウド (2 GB)", "Não salvar": "保存しない", "Salvar": "保存", "Diagnóstico": "診断", "Atualizar": "更新", "Câmera": "カメラ", "Luz": "ライト", "Luz ON": "ライトON", "Iniciar": "開始", "Reconectar": "再接続", "Parar": "停止", "Câmera desligada.": "カメラオフ。", "Ao vivo": "ライブ", "Erro": "エラー", "Ociosa": "待機中", "Imprimindo": "印刷中", "Pausada": "一時停止", "Concluída": "完了", "Tarefa de impressão": "印刷タスク", "Nenhuma impressão ativa": "アクティブな印刷なし", "Aguardando trabalho": "ジョブ待機中", "Controles disponíveis durante impressão.": "印刷中に操作可能です。", "Camadas": "レイヤー", "Restante": "残り時間", "Término": "終了予定", "Filamento": "フィラメント", "Pausar": "一時停止", "Retomar": "再開", "Pular peças": "オブジェクトスキップ", "Pular selecionadas": "選択をスキップ", "Pulada": "スキップ済", "Controle de impressão": "印刷コントロール", "Mesa": "ベッド", "Definir": "設定", "Modo de Velocidade": "速度モード", "Silencioso": "静音", "Padrão": "標準", "Esporte": "スポーツ", "Ventoinha": "ファン", "Assistência": "印刷アシスト", "Detecção IA": "AI検知", "Calibração": "キャリブレーション", "Gestão de materiais": "フィラメント管理", "Mover Eixos": "軸移動", "Extrusora": "エクストルーダー", "Disponível quando parada": "待機中のみ利用可能", "Cancelar": "キャンセル", "Fechar": "閉じる", "PEI Texturizada": "テクスチャPEI", "Low-Temp / Fria": "低温プレート", "PEI Lisa / Transfer": "スムースPEI", "Configurações da mesa aquecida": "ヒートベッド設定", "Configurações do bico": "ノズル設定", "Selecionar impressora da conta": "プリンターを選択", "Conectar conta Anycubic Cloud": "Anycubic Cloudに接続", "Entrar": "ログイン", "Desconectado": "未接続", "Verificando conta...": "アカウント確認中...", "Aço endurecido": "焼入れ鋼", "Latão": "真鍮", "Em andamento": "進行中", "Pronta para imprimir": "印刷準備完了", "Assistência de impressão": "印刷アシスト", "Detecção de IA": "AI検知", "Detecção de espaguete": "スパゲッティ検知", "Detecção de objetos estranhos": "異物検知", "Detecção de fim de filamento": "フィラメント切れ検知", "Detecção de entupimento": "ノズル詰まり検知", "Alimentação automática (ACE Pro)": "自動給紙 (ACE Pro)", "Detecção de tensão da correia": "ベルト張力検知", "Calibração PID": "PIDキャリブレーション", "Nivelamento da mesa": "ベッドレベリング", "Compensação de Ressonância": "共振補正", "Calibração de Fluxo": "フローキャリブレーション", "Aplicar calibração no próximo envio": "次回送信時にキャリブレーションを適用", "Iniciar Auto Leveling após trocar (desmarque se já está calibrada na máquina)": "交換後にオートレベリングを開始（校正済みの場合はオフ）", "Memória interna da impressora, USB e Nuvem Anycubic": "本体ストレージ・USB・Anycubicクラウド", "Pendrive (USB)": "USBメモリ", "Filtrar arquivos por nome...": "ファイル名で検索...", "Cores rápidas": "クイックカラー", "Cor personalizada": "カスタムカラー", "Material": "素材", "Visualização via nuvem sem interferir na impressão ativa.": "印刷に影響せずクラウドライブ映像を表示。", "Transmissão ao vivo ativa.": "ライブ配信中。", "Feche a câmera no app do celular e tente novamente.": "スマホアプリのカメラを閉じて再試行してください。", "Carregando peças da impressão...": "印刷オブジェクトを読み込み中...", "Nenhuma peça disponível para pular nesta impressão.": "スキップ可能なオブジェクトはありません。", "Iniciar impressão": "印刷開始", "Pronto para imprimir:": "印刷準備完了:", "Plugin atualizado!": "プラグインが更新されました！", "O monitoramento inicia automaticamente com a impressora selecionada.": "選択したプリンターで監視が自動的に開始されます。", "Enviando...": "送信中...", "Selecionar idioma": "言語を選択", "Carregando...": "読み込み中...", "Selecione uma impressora.": "プリンターを選択してください。", "Trocando impressora...": "プリンターを切替中...", "Remover arquivo": "ファイルを削除", "Sem impressora": "プリンターなし", "Falha no envio": "送信失敗", "Ponte erro": "ブリッジエラー", "Nenhuma peça identificada (ative Excluir objetos no OrcaSlicer).": "オブジェクトが見つかりません（OrcaSlicerでオブジェクト除外を有効にしてください）。", "Info do dispositivo": "デバイス情報", "PEI Lisa": "スムースPEI", "Placa Fria": "低温プレート", "0.4mm Aço end.": "0.4mm 焼入れ鋼", "0.4mm Latão": "0.4mm 真鍮", "Ponte offline": "ブリッジオフライン", "Ponte...": "ブリッジ...", "Copiado!": "コピーしました！", "Verificando...": "確認中...", "Reiniciar": "再起動", "Desligada": "オフ", "Conectando...": "接続中...", "Aguardando": "待機中", "Pronta": "準備完了", "Online": "オンライン", "Offline": "オフライン", "Pular peças na mesa": "プレート上のオブジェクトをスキップ", "Confirmar": "確認", "Limpar tudo": "すべてクリア", "4 canais": "4 チャンネル", "Em uso": "使用中", "Na tarefa": "ジョブ内", "Vazio": "空", "Clique no filamento para selecionar": "フィラメントをクリックして選択", "Editar": "編集", "Mover eixo": "軸移動", "Extrusor": "エクストルーダー", "Pronto": "準備完了", "Bloqueado na impressão": "印刷中はロック", "Modo de velocidade": "速度モード", "Calibração pré-impressão ativa para o próximo envio do OrcaSlicer.": "次回のOrcaSlicer送信時に印刷前キャリブレーションが有効です。", "Trocar a placa em Info do dispositivo ativa o Auto Leveling automaticamente.": "デバイス情報でプレートを変更するとオートレベリングが自動で有効になります。", "Excluir": "削除", "Imprimir": "印刷", "Imprimir agora": "今すぐ印刷", "Pré-impressão:": "印刷前:", "Nivelamento": "レベリング", "Ressonância": "共振補正", "Fluxo": "フロー", "Carregando arquivos...": "ファイル読み込み中...", "Buscando arquivos... aguarde alguns segundos.": "ファイルを取得中...数秒お待ちください。", "Nenhum arquivo encontrado aqui.": "ファイルが見つかりません。", "Nenhum arquivo corresponde ao filtro.": "フィルターに一致するファイルがありません。", "Memória interna": "本体ストレージ", "Pendrive USB": "USBメモリ", "Nuvem Anycubic": "Anycubicクラウド", "Home todos os eixos": "全軸ホーム", "Home todos os eixos (X, Y e Z)": "全軸ホーム (X, Y, Z)", "Home X e Y": "X・Y軸ホーム", "Home Z": "Z軸ホーム", "Mover Y+": "Y+移動", "Mover Y-": "Y-移動", "Mover X-": "X-移動", "Mover X+": "X+移動", "Subir Z": "Z+移動", "Descer Z": "Z-移動", "Movimento manual (Destravar motores)": "手動移動（モーター解除）", "Recuar filamento da extrusora": "フィラメントを退避", "Carregar / Extrudar canal selecionado": "選択チャンネルをロード/押出", "Editar cor e material do filamento selecionado": "選択フィラメントの色と素材を編集", "Ligar/Desligar luz da câmera": "カメラライトのオン/オフ", "Tela cheia": "全画面", "Forçar atualização da Anycubic Cloud": "Anycubicクラウドから強制更新", "Atualizar status, filamentos e trabalho da nuvem agora": "ステータス・フィラメント・ジョブを今すぐ更新", "Trocar impressora": "プリンターを切替", "Configurações da mesa aquecida / placa": "ヒートベッド/プレート設定", "Configurações do bico (diâmetro e material)": "ノズル設定（径・素材）", "Ver e imprimir arquivos salvos na impressora, USB ou Nuvem": "本体・USB・クラウドの保存ファイルを表示・印刷", "Copiar API Key da ponte local 127.0.0.1:5766": "ローカルブリッジ 127.0.0.1:5766 のAPIキーをコピー", "Verificar atualizações do plugin no GitHub": "GitHubでプラグインの更新を確認", "Parar impressão": "印刷を停止", "Motores destravados para movimento manual.": "手動移動のためモーターを解除しました。", "Extrudindo filamento no bico...": "ノズルからフィラメントを押出中...", "Recuando filamento na extrusora...": "フィラメントを退避中...", "Configurações salvas.": "設定を保存しました。", "Solicitação enviada para a impressora.": "プリンターにリクエストを送信しました。", "Dados atualizados da Anycubic Cloud.": "Anycubicクラウドからデータを更新しました。", "Atualizando dados da Anycubic Cloud...": "Anycubicクラウドのデータを更新中...", "Lista de peças atualizada.": "オブジェクト一覧を更新しました。", "Selecione pelo menos uma peça para pular.": "スキップするオブジェクトを1つ以上選択してください。", "A impressora está offline na nuvem.": "プリンターはクラウド上でオフラインです。", "A impressora está offline na Anycubic Cloud.": "プリンターはAnycubic Cloud上でオフラインです。", "Movimentação bloqueada durante impressão ativa.": "印刷中は軸移動がロックされています。", "Destravamento bloqueado durante impressão ativa.": "印刷中はモーター解除がロックされています。", "Controle de extrusor bloqueado durante impressão ativa.": "印刷中はエクストルーダー操作がロックされています。", "Modo de velocidade só pode ser alterado durante uma impressão.": "速度モードは印刷中のみ変更できます。", "Branco": "白", "Preto": "黒", "Verde": "緑", "Laranja": "オレンジ", "Vermelho": "赤", "Azul": "青", "Amarelo": "黄", "Dourado": "ゴールド", "Cinza": "グレー", "Rosa": "ピンク", "Alvo": "目標", "Aquecendo": "加熱中", "Aquecendo bocal": "ノズル加熱中", "Aquecendo mesa": "ベッド加熱中", "Nivelando mesa": "ベッドレベリング中", "Pausando...": "一時停止中...", "Retomando...": "再開中...", "Parando...": "停止中...", "Falhou / Parada": "失敗 / 停止", "Inativo": "非アクティブ", "Sem sinal": "信号なし", "Selecione uma impressora primeiro.": "先にプリンターを選択してください。", "Dados inválidos.": "無効なデータです。", "Consulta já em andamento.": "クエリは既に実行中です。", "PID Calibration": "PIDキャリブレーション", "Otimiza o controle de temperatura do bocal e da mesa para evitar flutuações.": "ノズルとベッドの温度制御を最適化し、温度変動を防ぎます。", "Resonance Compensation": "共振補正", "Mede e compensa vibrações mecânicas (Input Shaper) para maior precisão e velocidade.": "機械的振動（インプットシェーパー）を測定・補正し、精度と速度を向上させます。", "Auto Leveling": "オートレベリング", "LeviQ 3.0 mede e compensa desvios da placa de impressão. Ativado automaticamente ao trocar a placa.": "LeviQ 3.0 がビルドプレートの傾きを測定・補正します。プレート変更時に自動で有効になります。", "Active Noise Cancellation": "アクティブノイズキャンセリング", "Medição ativa de ruído dos motores para reduzir barulho durante a impressão.": "モーターノイズを能動的に測定・補正し、印刷中の動作音を低減します。", "Configurações de Detecção IA": "AI検知設定", "Detecção de Espaguete": "スパゲッティ検知", "Monitora falhas de extrusão via câmera durante a impressão.": "印刷中にカメラで押出不良を監視します。", "Detecção de Objetos Estranhos": "異物検知", "Verifica a mesa antes de iniciar a impressão.": "印刷開始前にビルドプレートを確認します。", "Alerta de ruptura de filamento": "フィラメント切れアラート", "Alerta e pausa a impressão ao detectar fim ou ruptura de filamento, evitando impressão vazia.": "フィラメント切れや断線を検知すると通知して一時停止し、空印刷を防ぎます。", "Alerta de entupimento de filamento": "ノズル詰まりアラート", "Alerta e pausa a impressão ao detectar obstrução anormal do bocal, evitando impressão vazia.": "ノズルの異常な詰まりを検知すると通知して一時停止し、空印刷を防ぎます。", "Alimentação automática": "自動給紙バックアップ", "Quando o filamento acabar, troca automaticamente para outro slot do mesmo tipo e cor para continuar a impressão.": "フィラメントが切れると、同じ素材・色の別スロットへ自動で切り替えて印刷を継続します。", "Detecção de correia": "ベルト検知", "Monitora o estado da correia e alerta ao detectar folga, deslizamento ou anomalias.": "ベルトの状態を監視し、緩みや滑り、異常を検知すると通知します。", "Câmera desligada. Clique em": "カメラはオフです。", "para abrir o vídeo ao vivo.": "をクリックしてライブ映像を開きます。"}};

  var I18N_DYN_EXTRA = {
    es: { stop: "Detener '$1' ahora? La impresión se cancelará definitivamente.", pause: "¿Pausar '$1'?", resume: "¿Reanudar '$1'?", plate: "$1 pieza(s) en la cama · $2 omitida(s)", skip: "¿Omitir $1 pieza(s) seleccionada(s)? Esto no se puede deshacer en esta impresión.", camErr: "Error de cámara ($1): ", target: "Objetivo ", channels: "$1 canales", editCh: "Editar Canal $1", editFil: "Editar Filamento — Canal $1", ch: "Canal $1", chActive: "Canal $1 (activo en boquilla)", chEmpty: "Canal $1: vacío (clic para seleccionar)", agoS: "hace $1s", agoM: "hace $1m", agoH: "hace $1h", localCloud: "$1 local · $2 nube", files: "$1 archivo(s)", dryerOff: "Secadora ACE Pro $1: apagada", dryerOn: "Secadora ACE Pro $1: secando $2", inside: " · interior $1", leftMin: " · quedan $1 min", estMin: "Tiempo estimado $1 min", estMins: "Tiempo estimado $1 minutos", fanSet: "Ventilador ajustado al $1%.", skipped: "Pieza(s) omitida(s): $1" },
    de: { stop: "'$1' jetzt stoppen? Der Druck wird endgültig abgebrochen.", pause: "'$1' pausieren?", resume: "'$1' fortsetzen?", plate: "$1 Objekt(e) auf dem Bett · $2 übersprungen", skip: "$1 ausgewählte(s) Objekt(e) überspringen? Dies kann in diesem Druck nicht rückgängig gemacht werden.", camErr: "Kamerafehler ($1): ", target: "Ziel ", channels: "$1 Kanäle", editCh: "Kanal $1 bearbeiten", editFil: "Filament bearbeiten — Kanal $1", ch: "Kanal $1", chActive: "Kanal $1 (aktiv in Düse)", chEmpty: "Kanal $1: leer (zum Auswählen klicken)", agoS: "vor $1s", agoM: "vor $1m", agoH: "vor $1h", localCloud: "$1 lokal · $2 Cloud", files: "$1 Datei(en)", dryerOff: "ACE Pro $1 Trockner: aus", dryerOn: "ACE Pro $1 Trockner: trocknet $2", inside: " · innen $1", leftMin: " · noch $1 Min.", estMin: "Geschätzte Zeit $1 Min.", estMins: "Geschätzte Zeit $1 Minuten", fanSet: "Lüfter auf $1% eingestellt.", skipped: "Übersprungene Objekte: $1" },
    fr: { stop: "Arrêter '$1' maintenant ? L'impression sera définitivement annulée.", pause: "Mettre en pause '$1' ?", resume: "Reprendre '$1' ?", plate: "$1 objet(s) sur le plateau · $2 ignoré(s)", skip: "Ignorer $1 objet(s) sélectionné(s) ? Cette action est irréversible pour cette impression.", camErr: "Erreur caméra ($1) : ", target: "Cible ", channels: "$1 canaux", editCh: "Modifier Canal $1", editFil: "Modifier Filament — Canal $1", ch: "Canal $1", chActive: "Canal $1 (actif dans buse)", chEmpty: "Canal $1 : vide (cliquer pour sélectionner)", agoS: "il y a $1s", agoM: "il y a $1m", agoH: "il y a $1h", localCloud: "$1 local · $2 cloud", files: "$1 fichier(s)", dryerOff: "Sécheur ACE Pro $1 : éteint", dryerOn: "Sécheur ACE Pro $1 : séchage $2", inside: " · intérieur $1", leftMin: " · $1 min restantes", estMin: "Temps estimé $1 min", estMins: "Temps estimé $1 minutes", fanSet: "Ventilateur réglé à $1%.", skipped: "Objet(s) ignoré(s) : $1" },
    it: { stop: "Fermare '$1' ora? La stampa verrà annullata definitivamente.", pause: "Mettere in pausa '$1'?", resume: "Riprendere '$1'?", plate: "$1 oggetto/i sul piatto · $2 saltato/i", skip: "Saltare $1 oggetto/i selezionato/i? Questa azione non può essere annullata.", camErr: "Errore fotocamera ($1): ", target: "Obiettivo ", channels: "$1 canali", editCh: "Modifica Canale $1", editFil: "Modifica Filamento — Canale $1", ch: "Canale $1", chActive: "Canale $1 (attivo nell'ugello)", chEmpty: "Canale $1: vuoto (clicca per selezionare)", agoS: "$1s fa", agoM: "$1m fa", agoH: "$1h fa", localCloud: "$1 locale · $2 cloud", files: "$1 file", dryerOff: "Essiccatore ACE Pro $1: spento", dryerOn: "Essiccatore ACE Pro $1: essiccazione $2", inside: " · interno $1", leftMin: " · $1 min rimasti", estMin: "Tempo stimato $1 min", estMins: "Tempo stimato $1 minuti", fanSet: "Ventola impostata al $1%.", skipped: "Oggetti saltati: $1" },
    zh: { stop: "立即停止 '$1'？打印将被永久取消。", pause: "暂停 '$1'？", resume: "继续 '$1'？", plate: "热床上 $1 个对象 · 已跳过 $2 个", skip: "跳过所选的 $1 个对象？本次打印中无法撤销。", camErr: "摄像头错误 ($1)：", target: "目标 ", channels: "$1 通道", editCh: "编辑通道 $1", editFil: "编辑耗材 — 通道 $1", ch: "通道 $1", chActive: "通道 $1（喷嘴使用中）", chEmpty: "通道 $1：空（点击选择）", agoS: "$1秒前", agoM: "$1分钟前", agoH: "$1小时前", localCloud: "$1 本地 · $2 云端", files: "$1 个文件", dryerOff: "ACE Pro $1 烘干：关闭", dryerOn: "ACE Pro $1 烘干：正在烘干 $2", inside: " · 内部 $1", leftMin: " · 剩余 $1 分钟", estMin: "预计时间 $1 分钟", estMins: "预计时间 $1 分钟", fanSet: "风扇已设为 $1%。", skipped: "已跳过对象：$1" },
    ru: { stop: "Остановить '$1' сейчас? Печать будет окончательно отменена.", pause: "Поставить '$1' на паузу?", resume: "Продолжить '$1'?", plate: "$1 объект(ов) на столе · пропущено $2", skip: "Пропустить выбранные объекты ($1)? Это нельзя отменить в текущей печати.", camErr: "Ошибка камеры ($1): ", target: "Цель ", channels: "$1 канала", editCh: "Редакт. канал $1", editFil: "Редактировать филамент — Канал $1", ch: "Канал $1", chActive: "Канал $1 (в сопле)", chEmpty: "Канал $1: пусто (нажмите для выбора)", agoS: "$1с назад", agoM: "$1м назад", agoH: "$1ч назад", localCloud: "$1 локально · $2 облако", files: "$1 файл(ов)", dryerOff: "Сушилка ACE Pro $1: выкл", dryerOn: "Сушилка ACE Pro $1: сушка $2", inside: " · внутри $1", leftMin: " · осталось $1 мин", estMin: "Примерное время $1 мин", estMins: "Примерное время $1 мин", fanSet: "Обдув установлен на $1%.", skipped: "Пропущено объектов: $1" },
    ja: { stop: "'$1' を今すぐ停止しますか？印刷は完全にキャンセルされます。", pause: "'$1' を一時停止しますか？", resume: "'$1' を再開しますか？", plate: "プレート上に $1 個 · スキップ済 $2 個", skip: "選択した $1 個のオブジェクトをスキップしますか？この印刷では元に戻せません。", camErr: "カメラエラー ($1): ", target: "目標 ", channels: "$1 チャンネル", editCh: "チャンネル $1 を編集", editFil: "フィラメント編集 — チャンネル $1", ch: "チャンネル $1", chActive: "チャンネル $1（ノズル使用中）", chEmpty: "チャンネル $1: 空（クリックして選択）", agoS: "$1秒前", agoM: "$1分前", agoH: "$1時間前", localCloud: "$1 本体 · $2 クラウド", files: "$1 件", dryerOff: "ACE Pro $1 乾燥: オフ", dryerOn: "ACE Pro $1 乾燥: 乾燥中 $2", inside: " · 内部 $1", leftMin: " · 残り $1 分", estMin: "予想時間 $1 分", estMins: "予想時間 $1 分", fanSet: "ファンを $1% に設定しました。", skipped: "スキップしたオブジェクト: $1" }
  };

  function translateText(pt, lang) {
    if (!lang || lang === "pt") return pt;
    var trimmed = pt.trim();
    if (!trimmed) return pt;
    var dict = I18N_EXTRA[lang];
    if (dict && dict[trimmed]) return pt.replace(trimmed, dict[trimmed]);
    var dyn = I18N_DYN_EXTRA[lang];
    if (dyn) {
      var out = trimmed;
      out = out.replace(/^Alvo\\s+/, dyn.target);
      out = out.replace(/^(\\d+) canais$/, dyn.channels);
      out = out.replace(/^Editar Canal\\s+(\\d+)$/, dyn.editCh);
      out = out.replace(/^Editar Filamento — Canal\\s+(\\d+)$/, dyn.editFil);
      out = out.replace(/^Canal\\s+(\\d+)\\s+\\(ativo no bico\\)$/, dyn.chActive);
      out = out.replace(/^Canal\\s+(\\d+):\\s+vazio\\s+\\(clique para selecionar\\)$/, dyn.chEmpty);
      out = out.replace(/^Canal\\s+(\\d+)$/, dyn.ch);
      out = out.replace(/^há\\s+(\\d+)\\s*s$/, dyn.agoS);
      out = out.replace(/^há\\s+(\\d+)\\s*m(?:in)?$/, dyn.agoM);
      out = out.replace(/^há\\s+(\\d+)\\s*h$/, dyn.agoH);
      out = out.replace(/^(\\d+)\\s+local\\s+·\\s+(\\d+)\\s+nuvem$/, dyn.localCloud);
      out = out.replace(/^(\\d+)\\s+arquivo\\(s\\)/, dyn.files);
      out = out.replace(/^Secadora ACE Pro (\\d+): desligada/, dyn.dryerOff);
      out = out.replace(/^Secadora ACE Pro (\\d+): secando (\\S+)/, dyn.dryerOn);
      out = out.replace(/ · interior (\\S+)/, dyn.inside);
      out = out.replace(/ · restam (\\d+) min/, dyn.leftMin);
      out = out.replace(/^Tempo estimado\\s+(\\d+)\\s*min$/, dyn.estMin);
      out = out.replace(/^Tempo estimado\\s+(\\d+)\\s+minutos$/, dyn.estMins);
      out = out.replace(/^Ventoinha ajustada para (\\d+)%\\.$/, dyn.fanSet);
      out = out.replace(/^Peça\\(s\\) pulada\\(s\\): (\\d+)$/, dyn.skipped);
      out = out.replace(/^Parar '(.+?)' agora\\? A impressão será cancelada definitivamente\\.$/, dyn.stop);
      out = out.replace(/^Pausar '(.+?)'\\?$/, dyn.pause);
      out = out.replace(/^Retomar '(.+?)'\\?$/, dyn.resume);
      out = out.replace(/^(\\d+)\\s+peça\\(s\\) na mesa\\s*·\\s*(\\d+)\\s+pulada\\(s\\)$/, dyn.plate);
      out = out.replace(/^Pular\\s+(\\d+)\\s+peça\\(s\\) selecionada\\(s\\)\\? Isso não pode ser desfeito nesta impressão\\.$/, dyn.skip);
      out = out.replace(/^Erro (vídeo|sinalização|oferta|Agora|câmera):\\s*/, dyn.camErr);
      if (out !== trimmed) return pt.replace(trimmed, out);
    }
    return translateTextToEn(pt);
  }

  function translateTextToEn(pt) {
    var trimmed = pt.trim();
    if (!trimmed) return pt;
    if (I18N_EN[trimmed]) return pt.replace(trimmed, I18N_EN[trimmed]);
    var out = trimmed;
    out = out.replace(/^Alvo\\s+/, "Target ");
    out = out.replace(/Aço\\s+end\\.?/gi, "Hardened Steel");
    out = out.replace(/Aço\\s+Inox/gi, "Stainless Steel");
    out = out.replace(/Latão/gi, "Brass");
    out = out.replace(/\\(antigo\\)/g, "(stale)");
    out = out.replace(/^(\\d+) canais$/, "$1 channels");
    out = out.replace(/^Secadora ACE Pro (\\d+): desligada/, "ACE Pro $1 dryer: off");
    out = out.replace(/^Secadora ACE Pro (\\d+): secando (\\S+)/, "ACE Pro $1 dryer: drying $2");
    out = out.replace(/ · restam (\\d+) min/, " · $1 min left");
    out = out.replace(/ · interior (\\S+)/, " · inside $1");
    out = out.replace(/\\s+\\|\\s+Secadora ACE Pro (\\d+): desligada/, "  |  ACE Pro $1 dryer: off");
    out = out.replace(/^Editar Canal\\s+(\\d+)$/, "Edit Channel $1");
    out = out.replace(/^Editar Filamento — Canal\\s+(\\d+)$/, "Edit Filament — Channel $1");
    out = out.replace(/^Canal\\s+(\\d+)\\s+\\(ativo no bico\\)$/, "Channel $1 (active in nozzle)");
    out = out.replace(/^Canal\\s+(\\d+):\\s+vazio\\s+\\(clique para selecionar\\)$/, "Channel $1: empty (click to select)");
    out = out.replace(/^Canal\\s+(\\d+):\\s+(.+?)\\s+\\(em uso no bico\\)$/, "Channel $1: $2 (in use at nozzle)");
    out = out.replace(/^Canal\\s+(\\d+):\\s+(.+?)\\s+\\(na tarefa atual\\)$/, "Channel $1: $2 (in current job)");
    out = out.replace(/^Canal\\s+(\\d+):\\s+/, "Channel $1: ");
    out = out.replace(/^Canal\\s+(\\d+)\\s+em uso$/, "Channel $1 in use");
    out = out.replace(/^Canais?\\s+([\\d,\\s]+)\\s+na tarefa$/, "Channel(s) $1 in job");
    out = out.replace(/^Canal\\s+(\\d+)$/, "Channel $1");
    out = out.replace(/^Tempo estimado\\s+(\\d+)\\s*min$/, "Estimated time $1 min");
    out = out.replace(/^Tempo estimado\\s+(\\d+)\\s+minutos$/, "Estimated time $1 minutes");
    out = out.replace(/^Placa alterada\\s+\\((.+?)\\)\\s+→\\s+Auto Leveling ativo para a próxima impressão\\.$/, "Build plate changed ($1) → Auto Leveling enabled for next print.");
    out = out.replace(/^(\\d+)\\s+local\\s+·\\s+(\\d+)\\s+nuvem$/, "$1 local · $2 cloud");
    out = out.replace(/^(\\d+)\\s+arquivo\\(s\\)/, "$1 file(s)");
    out = out.replace(/^há\\s+(\\d+)\\s*s$/, "$1s ago");
    out = out.replace(/^há\\s+(\\d+)\\s*m(?:in)?$/, "$1m ago");
    out = out.replace(/^há\\s+(\\d+)\\s*h$/, "$1h ago");
    out = out.replace(/^Purgando canal\\s+(\\d+)$/, "Purging channel $1");
    out = out.replace(/^Alimentando canal\\s+(\\d+)$/, "Feeding channel $1");
    out = out.replace(/^Retraindo canal\\s+(\\d+)$/, "Retracting channel $1");
    out = out.replace(/^Alimentando ACE\\s+(\\d+)\\s*·\\s*Canal\\s+(\\d+)$/, "Feeding ACE $1 · Channel $2");
    out = out.replace(/^Retraindo ACE\\s+(\\d+)\\s*·\\s*Canal\\s+(\\d+)$/, "Retracting ACE $1 · Channel $2");
    out = out.replace(/^Aquecendo bocal\\s*\\((.+)\\)$/, "Heating nozzle ($1)");
    out = out.replace(/^Resfriando bocal\\s*\\((.+)\\)$/, "Cooling nozzle ($1)");
    out = out.replace(/^Aquecendo mesa\\s*\\((.+)\\)$/, "Heating bed ($1)");
    out = out.replace(/^Resfriando mesa\\s*\\((.+)\\)$/, "Cooling bed ($1)");
    out = out.replace(/^Secando filamento\\s*\\((.+)\\)$/, "Drying filament ($1)");
    out = out.replace(/^Impressão iniciada em\\s+(.+)$/, "Print started on $1");
    out = out.replace(/^Arquivo excluído:\\s+(.+)$/, "File deleted: $1");
    out = out.replace(/^Luz da câmera\\s+ligada\\.$/, "Camera light ON.");
    out = out.replace(/^Luz da câmera\\s+desligada\\.$/, "Camera light OFF.");
    out = out.replace(/^Parando impressão\\.\\.\\.$/, "Stopping print...");
    out = out.replace(/^Pausando impressão\\.\\.\\.$/, "Pausing print...");
    out = out.replace(/^Retomando impressão\\.\\.\\.$/, "Resuming print...");
    out = out.replace(/^Iniciar impressão de\\s+/, "Start printing ");
    out = out.replace(/^Excluir permanentemente\\s+/, "Permanently delete ");
    out = out.replace(/^Atualizado para v/, "Updated to v");
    out = out.replace(/^Parar '(.+?)' agora\\? A impressão será cancelada definitivamente\\.$/, "Stop '$1' now? The print will be permanently canceled.");
    out = out.replace(/^Pausar '(.+?)'\\?$/, "Pause '$1'?");
    out = out.replace(/^Retomar '(.+?)'\\?$/, "Resume '$1'?");
    out = out.replace(/^(\\d+)\\s+peça\\(s\\) na mesa\\s*·\\s*(\\d+)\\s+pulada\\(s\\)$/, "$1 object(s) on plate · $2 skipped");
    out = out.replace(/^Pular\\s+(\\d+)\\s+peça\\(s\\) selecionada\\(s\\)\\? Isso não pode ser desfeito nesta impressão\\.$/, "Skip $1 selected object(s)? This cannot be undone for this print.");
    out = out.replace(/^Erro (vídeo|sinalização|oferta|Agora|câmera):\\s*/, "Camera error ($1): ");
    out = out.replace(/^Ventoinha ajustada para (\\d+)%\\.$/, "Fan set to $1%.");
    out = out.replace(/^Peça\\(s\\) pulada\\(s\\): (\\d+)$/, "Skipped object(s): $1");
    out = out.replace(/^Calibração iniciada na Kobra X \\((\\d+) rotina\\(s\\)\\)\\.$/, "Calibration started ($1 routine(s)).");
    out = out.replace(/^(\\d+) arquivo\\(s\\) na Nuvem Anycubic\\.$/, "$1 file(s) in Anycubic Cloud.");
    out = out.replace(/^(\\d+) arquivo\\(s\\) encontrado\\(s\\) \\((.+?)\\)\\.$/, "$1 file(s) found ($2).");
    out = out.replace(/^Arquivo removido da Nuvem Anycubic: (.+)$/, "File removed from Anycubic Cloud: $1");
    out = out.replace(/^Já existe uma impressão em andamento em (.+)\\.$/, "A print is already running on $1.");
    out = out.replace(/^Erro ao enviar comando: (.+)$/, "Error sending command: $1");
    out = out.replace(/^Não foi possível destravar motores: (.+)$/, "Could not unlock steppers: $1");
    if (out !== trimmed) return pt.replace(trimmed, out);
    return pt;
  }

  var _applyingLang = false;
  var _langObs = null;
  function applyDashboardLang(lang) {
    if (_applyingLang) return;
    _applyingLang = true;
    if (_langObs) { try { _langObs.disconnect(); } catch (e) {} }
    try {
      var isForeign = (lang && lang !== "pt");
      var isEn = isForeign;
      var sel = $("langSelect");
      if (sel && sel.value !== lang) sel.value = lang || "pt";
      var searchIn = $("filesSearchInput");
      if (searchIn) searchIn.placeholder = translateText("Filtrar arquivos por nome...", lang);
      if ($("signinTitle")) $("signinTitle").textContent = isEn ? "Sign in to Anycubic Cloud" : "Conectar conta Anycubic Cloud";
      if ($("btnAutoDetectLogin")) $("btnAutoDetectLogin").textContent = isEn ? "Auto-detect (Anycubic Slicer Next)" : "Detectar automaticamente (Anycubic Slicer Next)";
      if ($("signinSteps")) {
        $("signinSteps").innerHTML = isEn
          ? '1. Open <b>Anycubic Slicer Next</b> and sign in to your Anycubic account.<br>2. Click <b>Auto-detect</b> above, or paste your RS256 token below (starts with <code>eyJ...</code>):'
          : '1. Abra o <b>Anycubic Slicer Next</b> e faça login na sua conta Anycubic.<br>2. Clique em <b>Detectar automaticamente</b> acima, ou cole abaixo o seu token RS256 (começa com <code>eyJ...</code>):';
      }
      if ($("quickTokenInput")) $("quickTokenInput").placeholder = isEn ? "Paste RS256 token (eyJ...) or log line here..." : "Cole o token RS256 (eyJ...) ou linha do log aqui...";
      if ($("btnQuickLogin")) $("btnQuickLogin").textContent = isEn ? "Sign in" : "Entrar";
      if ($("signinManualSummary")) $("signinManualSummary").textContent = isEn ? "How to find the token manually (Windows / macOS / Linux)?" : "Como encontrar o token manualmente (Windows / macOS / Linux)?";
      if ($("signinManualBody")) {
        var macCmd = "grep -rhoE &#39;eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\\\\.[A-Za-z0-9_-]+\\\\.[A-Za-z0-9_-]+&#39; ~/Library/Application\\\\ Support/AnycubicSlicerNext/log/ | tail -n 1 | pbcopy";
        $("signinManualBody").innerHTML = isEn
          ? '<b>Windows:</b> search for <code>eyJhbGciOiJSUzI1NiIs</code> inside <code>%APPDATA%\\\\AnycubicSlicerNext\\\\log\\\\</code> (<code>.log</code> or <code>.log.0</code> files).<br><b>macOS (v2.0.0.7+):</b> open Terminal after signing in to Anycubic Slicer Next and run:<br><code style="display:block; margin:4px 0; padding:5px 7px; background:var(--surface-2); border-radius:5px; user-select:all; word-break:break-all;">' + macCmd + '</code>Then paste (Cmd+V) above and click <b>Sign in</b>.'
          : '<b>Windows:</b> procure por <code>eyJhbGciOiJSUzI1NiIs</code> nos logs em <code>%APPDATA%\\\\AnycubicSlicerNext\\\\log\\\\</code> (arquivos <code>.log</code> ou <code>.log.0</code>).<br><b>macOS (v2.0.0.7+):</b> abra o Terminal após logar no Anycubic Slicer Next e execute:<br><code style="display:block; margin:4px 0; padding:5px 7px; background:var(--surface-2); border-radius:5px; user-select:all; word-break:break-all;">' + macCmd + '</code>Depois é só colar (Cmd+V) no campo acima e clicar em <b>Entrar</b>.';
      }
      var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
      var node;
      while ((node = walker.nextNode())) {
        var parent = node.parentElement;
        if (!parent) continue;
        var tag = parent.tagName;
        var cur = node.nodeValue || "";
        if (!cur.trim()) continue;
        if (tag === "SCRIPT" || tag === "STYLE" || tag === "PRE" || parent.id === "langSelect" || parent.id === "devCn" || parent.id === "printerModel" || (parent.id === "loginState" && cur.indexOf("@") >= 0) || (parent.closest && parent.closest("#signinBlock"))) continue;
        if (isEn) {
          if (node._i18nLastEn !== cur) {
            node._i18nPt = cur;
          }
          var en = translateText(node._i18nPt || cur, lang);
          if (en !== cur) {
            node.nodeValue = en;
            node._i18nLastEn = en;
          }
        } else if (node._i18nPt && node._i18nLastEn === cur) {
          node.nodeValue = node._i18nPt;
          node._i18nLastEn = null;
        }
      }
      document.querySelectorAll("[title]").forEach(function (el) {
        if (el.id === "file") return;
        var t = el.getAttribute("title") || "";
        if (!t.trim()) return;
        if (isEn) {
          if (el._i18nTitleLastEn !== t) el._i18nTitlePt = t;
          var tEn = translateText(el._i18nTitlePt || t, lang);
          if (tEn !== t) {
            el.setAttribute("title", tEn);
            el._i18nTitleLastEn = tEn;
          }
        } else if (el._i18nTitlePt && el._i18nTitleLastEn === t) {
          el.setAttribute("title", el._i18nTitlePt);
          el._i18nTitleLastEn = null;
        }
      });
    } finally {
      _applyingLang = false;
      if (_langObs && document.body) {
        try { _langObs.observe(document.body, { childList: true, characterData: true, subtree: true }); } catch (e) {}
      }
    }
  }

  // Live DOM observer so modals, notices, theme toggles, and spool clicks translate immediately
  if (typeof MutationObserver !== "undefined") {
    var _langRaf = false;
    _langObs = new MutationObserver(function () {
      if (_applyingLang || currentLang === "pt" || _langRaf) return;
      _langRaf = true;
      requestAnimationFrame(function () {
        _langRaf = false;
        applyDashboardLang(currentLang);
      });
    });
    _langObs.observe(document.body, { childList: true, characterData: true, subtree: true });
  }

  if ($("langSelect")) {
    $("langSelect").onchange = function () {
      var v = $("langSelect").value || "pt";
      currentLang = v;
      window._wbLangManualLock = true;
      setTimeout(function () { window._wbLangManualLock = false; }, 3500);
      try { localStorage.setItem("wb_lang", currentLang); } catch (e) {}
      applyDashboardLang(currentLang);
      B.postMessage({
        type: "wb_set_print_prefs",
        _section: "language",
        language: currentLang
      });
    };
  }
  applyDashboardLang(currentLang);
  if ($("btnAutoDetectLogin")) {
    $("btnAutoDetectLogin").onclick = function () {
      B.postMessage({ type: "wb_autodetect_login" });
    };
  }
  if ($("btnQuickLogin")) {
    $("btnQuickLogin").onclick = function () {
      var inp = $("quickTokenInput");
      var tok = inp ? (inp.value || "").trim() : "";
      if (!tok) { if (inp) inp.focus(); return; }
      B.postMessage({ type: "wb_login_token", token: tok });
    };
  }
  if ($("btnSaveCloud")) {
    $("btnSaveCloud").onclick = function () {
      var nextVal = !(lastPrefs && lastPrefs.save_to_cloud);
      B.postMessage({
        type: "wb_set_print_prefs",
        _section: "cloud_storage",
        save_to_cloud: nextVal
      });
    };
  }
  ["slotModal", "diagModal", "assistModal", "aiModal", "calibModal", "plateModal", "nozzleModal", "filesModal"].forEach(function (id) {
    $(id).onclick = function (e) { if (e.target === $(id)) closeModal(id); };
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeAllModals();
  });

  $("btnCamStart").onclick = camStart;
  $("btnCamReconnect").onclick = camStart;
  $("btnCamStop").onclick = function () { camStop(false); };
  window.addEventListener("beforeunload", function () {
    if (camState !== "idle") { camCleanup(); B.postMessage({ type: "webcam_stop" }); }
  });

  renderFilaments({});
  if (hasOrca) {
    function poll() { B.postMessage({ type: "poll" }); }
    poll();
    setInterval(poll, 2000);
  }
})();
</script>
</body>
</html>
"""

CONFIG_UI_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body { font-family: var(--orca-font, system-ui); margin: 0; padding: 14px; color: var(--orca-fg, #222); background: var(--orca-bg, #fff); }
  h3 { margin: 0 0 4px; font-size: 16px; }
  .muted { color: var(--orca-muted, #777); font-size: 12px; }
  label { display: block; margin-top: 14px; font-size: 12px; font-weight: 600; }
  textarea { width: 100%; box-sizing: border-box; margin-top: 6px; padding: 8px; border-radius: 6px;
             border: 1px solid var(--orca-border, #ccc); background: var(--orca-bg, #fff); color: var(--orca-fg, #222);
             font-family: ui-monospace, monospace; font-size: 11px; }
  input[type=text] { width: 100%; box-sizing: border-box; margin-top: 6px; padding: 8px; border-radius: 6px;
             border: 1px solid var(--orca-border, #ccc); background: var(--orca-bg, #fff); color: var(--orca-fg, #222);
             font-family: ui-monospace, monospace; font-size: 12px; }
  button { margin-top: 10px; padding: 7px 14px; border-radius: 7px; border: 1px solid var(--orca-border, #ccc);
           background: var(--orca-accent, #009688); color: var(--orca-accent-fg, #fff); cursor: pointer; font-size: 13px; }
  #status { margin-top: 12px; padding: 8px 10px; border-radius: 7px; font-size: 12px;
            background: var(--orca-border, #f2f2f2); }
  details { margin-top: 14px; font-size: 12px; }
  code { font-family: ui-monospace, monospace; }
</style>
</head>
<body>
  <h3>Anycubic Cloud</h3>
  <div class="muted">Sign in with your Anycubic account to use cloud printing and the camera.</div>

  <div id="status">Loading…</div>

  <label for="token">Access token (paste from Anycubic Slicer Next)</label>
  <textarea id="token" rows="6" spellcheck="false"
    placeholder="Paste the token from Anycubic Slicer Next logs (starts with eyJ...)"></textarea>
  <button id="save">Save &amp; sign in</button>

  <label for="watch">G-code watch folder</label>
  <input id="watch" type="text" spellcheck="false" placeholder="~/Downloads">
  <button id="saveFolder">Save folder</button>
  <div class="muted" style="margin-top:6px">
    The plugin can only read files inside <b>Downloads</b>, <b>Desktop</b> or
    <b>Documents</b>. Leave this empty to use <code>~/Downloads</code>.
  </div>

  <details>
    <summary class="muted">Where do I get the token? (Windows / macOS / Linux)</summary>
    <div class="muted" style="margin-top:8px; line-height:1.5">
      1. Open <b>Anycubic Slicer Next</b> and sign in with your Anycubic account.<br>
      2. Open the <b>Anycubic Cloud</b> tab and click <b>Detectar automaticamente</b> — the plugin scans both <code>.log</code> and <code>.log.0</code> files automatically.<br>
      3. <b>macOS (v2.0.0.7+) manual tip:</b> run in Terminal to copy the token to your clipboard:<br>
      <code>grep -rhoE 'eyJhbGciOiJSUzI1NiIs[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+' ~/Library/Application\\ Support/AnycubicSlicerNext/log/ | tail -n 1 | pbcopy</code><br>
      4. <b>Windows manual tip:</b> search for <code>eyJhbGciOiJSUzI1NiIs</code> inside <code>%APPDATA%\\AnycubicSlicerNext\\log\\</code>.<br>
      The token is valid for about a year and stops working if you change your password.
    </div>
  </details>
  <div class="muted" style="margin-top:8px; font-size:11px; opacity:0.8;">
    <b>Expired token?</b> If login fails with <b>code 0</b> ("Failed to get user info"),
    your token has expired. Sign in to <b>Anycubic Slicer Next</b> again, then click
    <b>Save & sign in</b> — the plugin will pick up the fresh token.
  </div>

<script>
(function () {
  var B = window.orca;
  var statusEl = document.getElementById("status");
  var tokenEl = document.getElementById("token");
  var watchEl = document.getElementById("watch");

  function config() {
    try {
      var value = B.getConfig();
      if (typeof value === "string") return JSON.parse(value || "{}");
      return value || {};
    } catch (e) { return {}; }
  }

  function refresh() {
    var cfg = config();
    watchEl.value = cfg.watch_dir || "";
    watchEl.placeholder = "~/Downloads";
    if (cfg.logged_in && cfg.email) {
      statusEl.textContent = "Signed in as " + cfg.email;
      statusEl.style.color = "#00796b";
      tokenEl.placeholder = "Already signed in — paste a new token to switch accounts";
    } else if (cfg.email) {
      statusEl.textContent = "Last account: " + cfg.email + " — not currently signed in";
    } else {
      statusEl.textContent = "Not signed in yet.";
    }
  }

  document.getElementById("save").onclick = function () {
    var token = (tokenEl.value || "").trim();
    if (!token) {
      statusEl.textContent = "Paste a token first.";
      return;
    }
    var cfg = config();
    cfg.rs256_token = token;
    cfg.email = cfg.email || "";
    cfg.watch_dir = (watchEl.value || "").trim();
    B.saveConfig(cfg);
    statusEl.textContent = "Saved. Open the Anycubic Cloud tab — sign-in starts automatically.";
  };

  document.getElementById("saveFolder").onclick = function () {
    var cfg = config();
    cfg.watch_dir = (watchEl.value || "").trim();
    B.saveConfig(cfg);
    statusEl.textContent = cfg.watch_dir
      ? "Watch folder saved. The dashboard picks it up within a few seconds."
      : "Watch folder reset to ~/Downloads.";
  };

  refresh();
})();
</script>
</body>
</html>
"""

LOGIN_DIALOG_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  body { font-family: var(--orca-font, system-ui); margin: 0; padding: 16px; color: var(--orca-fg, #222); background: var(--orca-bg, #fff); }
  h3 { margin: 0 0 6px; font-size: 16px; }
  .muted { color: var(--orca-muted, #777); font-size: 12px; line-height: 1.5; }
  textarea { width: 100%; box-sizing: border-box; margin-top: 10px; padding: 8px; border-radius: 6px;
             border: 1px solid var(--orca-border, #ccc); background: var(--orca-bg, #fff); color: var(--orca-fg, #222);
             font-family: ui-monospace, monospace; font-size: 11px; }
  .row { display: flex; gap: 10px; justify-content: flex-end; margin-top: 12px; }
  button { padding: 7px 14px; border-radius: 7px; border: 1px solid var(--orca-border, #ccc);
           background: var(--orca-bg, #fff); color: var(--orca-fg, #222); cursor: pointer; font-size: 13px; }
  button.primary { background: var(--orca-accent, #009688); border-color: var(--orca-accent, #009688);
                   color: var(--orca-accent-fg, #fff); }
  code { font-family: ui-monospace, monospace; }
  .hint-row { display: flex; gap: 10px; justify-content: flex-start; margin-top: 8px; }
  .hint-row button { font-size: 11px; padding: 4px 10px; }
  #toast { position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
           padding: 10px 16px; border-radius: 8px; background: rgba(0,0,0,.85); color: #fff;
           font-size: 12px; display: none; z-index: 100; max-width: 90%; text-align: center; }
</style>
</head>
<body>
  <h3>Sign in to Anycubic Cloud</h3>
  <div class="muted">
    Paste the <b>access token</b> from <b>Anycubic Slicer Next</b> for your account.
    It starts with <code>eyJ...</code>.
    You can also paste the whole JSON response containing <code>access_token</code>.
  </div>
  <div class="muted" style="margin-top:8px; font-size:11px; opacity:0.8;">
    <b>Token expired?</b> If you see "Login rejected (code 0): Failed to get user info",
    your token has expired. Open <b>Anycubic Slicer Next</b>, sign in, then click
    <b>Sign in</b> here — the plugin auto-detects the fresh token from logs.
  </div>
  <div id="cachedAccount" class="muted" style="margin-top:6px;"></div>
  <textarea id="token" rows="7" spellcheck="false" placeholder="Paste token here (starts with eyJ...)"></textarea>
  <div class="hint-row">
    <button id="btnOpenLogs">Open log folder</button>
  </div>
  <div class="row">
    <button id="cancel">Cancel</button>
    <button id="ok" class="primary">Sign in</button>
  </div>
  <div id="toast"></div>
<script>
(function () {
  var orca = window.orca;
  function submit() {
    var token = (document.getElementById("token").value || "").trim();
    if (!token) { document.getElementById("token").focus(); return; }
    orca.submit({ token: token });
  }
  function showToast(msg) {
    var t = document.getElementById("toast");
    t.textContent = msg;
    t.style.display = "block";
    setTimeout(function () { t.style.display = "none"; }, 5000);
  }
  document.getElementById("ok").onclick = submit;
  document.getElementById("cancel").onclick = function () { orca.submit({ token: "" }); };
  document.getElementById("btnOpenLogs").onclick = function () { orca.submit({ action: "open_logs" }); };
  window.addEventListener("message", function (ev) {
    var data = ev.data;
    if (!data || !data.type) return;
    if (data.type === "fill_token") {
      document.getElementById("token").value = data.token;
      showToast("Token filled from logs.");
    } else if (data.type === "toast") {
      showToast(data.message);
    }
  });
  document.getElementById("token").focus();
})();
</script>
</body>
</html>
"""

START_PRINT_DIALOG_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<style>
  :root {
    --bg: #1c1c1e;
    --surface: #232325;
    --surface-2: #2b2b2e;
    --border: #36363a;
    --fg: #ededef;
    --fg-muted: #9898a0;
    --accent: #00796b;
    --accent-hover: #00897b;
    --accent-soft: rgba(0, 150, 136, 0.16);
    --danger: #e57373;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 16px 18px;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    font-size: 13px; color: var(--fg); background: var(--bg);
    user-select: none;
  }
  .head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 12px; }
  .head-label { font-size: 12px; color: var(--fg-muted); flex-shrink: 0; }
  .head-name {
    font-size: 13px; font-weight: 600; color: var(--fg);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .preview-box {
    position: relative; height: 170px; border-radius: 8px;
    background: linear-gradient(180deg, #2a2d34 0%, #202227 100%);
    border: 1px solid var(--border);
    display: flex; align-items: center; justify-content: center;
    overflow: hidden; margin-bottom: 12px;
  }
  .preview-box img { max-width: 100%; max-height: 158px; object-fit: contain; display: none; }
  .preview-empty { color: var(--fg-muted); font-size: 12px; }
  .preview-printer {
    position: absolute; top: 8px; left: 10px;
    font-size: 11px; color: rgba(237,237,239,0.78);
    background: rgba(0,0,0,0.35); padding: 2px 7px; border-radius: 4px;
  }
  .preview-printer-select {
    position: absolute; top: 8px; left: 10px; z-index: 2;
    font-size: 11.5px; font-weight: 600; color: var(--fg);
    background: rgba(24,24,27,0.92); border: 1px solid var(--border);
    border-radius: 5px; padding: 4px 8px; outline: none; cursor: pointer;
    max-width: 260px;
  }
  .preview-printer-select:hover, .preview-printer-select:focus {
    border-color: var(--accent);
  }
  .preview-stats {
    position: absolute; left: 10px; bottom: 10px;
    background: rgba(24,24,27,0.86); border: 1px solid rgba(255,255,255,0.08);
    border-radius: 6px; padding: 6px 10px;
    display: flex; flex-direction: column; gap: 3px; font-size: 11.5px;
  }
  .stat-line { display: flex; align-items: center; gap: 6px; color: var(--fg); }
  .stat-line span { color: var(--fg-muted); }

  .sec-title {
    font-size: 11.5px; font-weight: 600; color: var(--fg-muted);
    text-transform: uppercase; letter-spacing: 0.4px; margin: 10px 0 6px;
    display: flex; align-items: center; justify-content: space-between;
  }
  .printer-slots-strip { display: inline-flex; align-items: center; gap: 5px; }
  .mini-slot {
    width: 15px; height: 15px; border-radius: 4px;
    border: 1px solid rgba(255,255,255,0.22);
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 9px; font-weight: 700; color: #fff; text-shadow: 0 1px 2px rgba(0,0,0,0.7);
  }
  .mini-slot.empty { background: transparent; border-style: dashed; color: var(--fg-muted); text-shadow: none; }

  .map-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
    gap: 8px; margin-bottom: 12px;
  }
  .map-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 7px; overflow: hidden;
  }
  .map-top {
    padding: 7px 10px; display: flex; align-items: center; justify-content: space-between;
    font-size: 12px; font-weight: 600;
  }
  .map-top small { font-weight: 500; opacity: 0.85; font-size: 11px; }
  .map-bottom {
    padding: 0; background: var(--surface-2);
    border-top: 1px solid rgba(128,128,128,0.28);
    display: flex; align-items: stretch;
    transition: background 0.15s ease, color 0.15s ease;
  }
  .map-bottom select {
    flex: 1; width: 100%; background: transparent; color: inherit;
    border: none; border-radius: 0;
    padding: 8px 10px; font-size: 12px; font-weight: 600;
    outline: none; cursor: pointer;
  }
  .map-bottom select:focus {
    box-shadow: inset 0 0 0 2px rgba(255,255,255,0.45);
  }
  .map-bottom select option {
    background: var(--bg); color: var(--fg); font-weight: 500;
  }

  .checks-grid {
    display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 14px;
  }
  .chk-card {
    display: flex; align-items: center; gap: 8px;
    padding: 8px 10px; border-radius: 6px;
    background: var(--surface); border: 1px solid var(--border);
    cursor: pointer; font-size: 12.5px; color: var(--fg);
  }
  .chk-card:hover { border-color: #4d4d54; }
  .chk-card input { width: 15px; height: 15px; accent-color: var(--accent); cursor: pointer; margin: 0; }

  .footer {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; padding-top: 10px; border-top: 1px solid var(--border);
  }
  .remember-chk {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 11.5px; color: var(--fg-muted); cursor: pointer;
  }
  .remember-chk input { accent-color: var(--accent); margin: 0; }
  .actions { display: flex; gap: 8px; }
  button {
    padding: 7px 16px; border-radius: 6px; font-size: 12.5px; font-weight: 500;
    cursor: pointer; border: 1px solid var(--border);
    background: var(--surface); color: var(--fg);
  }
  button:hover { background: var(--surface-2); }
  button.primary {
    background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600;
  }
  button.primary:hover { background: var(--accent-hover); }
  button.primary:disabled {
    opacity: 0.45; cursor: not-allowed; background: var(--surface-2); border-color: var(--border); color: var(--fg-muted);
  }
  .printer-warn {
    display: none; margin: -4px 0 10px; padding: 7px 10px; border-radius: 6px;
    background: rgba(229, 115, 115, 0.14); border: 1px solid rgba(229, 115, 115, 0.42);
    color: #ffb4b4; font-size: 12px; line-height: 1.35;
  }
  .printer-warn.show { display: block; }
</style>
</head>
<body>
  <div class="head">
    <span class="head-label">Tarefa de impressão:</span>
    <span id="jobName" class="head-name">-</span>
  </div>

  <div class="preview-box">
    <span id="printerBadge" class="preview-printer">Anycubic Kobra X</span>
    <select id="printerSelect" class="preview-printer-select" style="display:none;" title="Escolher impressora de destino"></select>
    <img id="thumbImg" alt="Prévia 3D">
    <span id="thumbEmpty" class="preview-empty">Sem miniatura 3D no G-code</span>
    <div id="previewStats" class="preview-stats" style="display:none;">
      <div id="statTime" class="stat-line"></div>
      <div id="statMat" class="stat-line"></div>
      <div id="statPurge" class="stat-line" style="display:none;"></div>
    </div>
  </div>
  <div id="printerWarn" class="printer-warn"></div>

  <div class="sec-title">
    <span>Mapeamento de filamentos</span>
    <span id="printerStrip" class="printer-slots-strip" title="Canais carregados na impressora"></span>
  </div>
  <div id="mapGrid" class="map-grid"></div>

  <div class="sec-title"><span>Pré-impressão e calibração</span></div>
  <div class="checks-grid">
    <label class="chk-card"><input id="chkLevel" type="checkbox"><span>Nivelamento da mesa</span></label>
    <label class="chk-card"><input id="chkRes" type="checkbox"><span>Compensação de Ressonância</span></label>
    <label class="chk-card"><input id="chkTimelapse" type="checkbox"><span>Timelapse</span></label>
    <label class="chk-card"><input id="chkFlow" type="checkbox"><span>Calibração de Fluxo</span></label>
  </div>

  <div class="footer">
    <div style="display:flex; flex-direction:column; gap:4px;">
      <label class="remember-chk">
        <input id="chkConfirm" type="checkbox" checked>
        <span>Sempre abrir esta tela ao imprimir</span>
      </label>
      <label class="remember-chk" title="Se desmarcado, o arquivo é temporário e não ocupa a cota de 2 GB da nuvem Anycubic">
        <input id="chkSaveCloud" type="checkbox">
        <span>Manter arquivo na nuvem (cota 2 GB)</span>
      </label>
    </div>
    <div class="actions">
      <button id="btnCancel" type="button">Cancelar</button>
      <button id="btnStart" type="button" class="primary">Iniciar impressão</button>
    </div>
  </div>

<script>
(function () {
  var PAYLOAD = __START_PRINT_PAYLOAD__;
  var orca = window.orca;
  var printersList = Array.isArray(PAYLOAD.printers) && PAYLOAD.printers.length
    ? PAYLOAD.printers
    : [{
        id: PAYLOAD.printer_id,
        name: PAYLOAD.printer_name || "Anycubic Kobra X",
        online: true,
        slots: PAYLOAD.printer_slots || [],
        suggested: PAYLOAD.suggested || []
      }];
  var activePrinterId = PAYLOAD.printer_id != null ? PAYLOAD.printer_id : printersList[0].id;
  var slots = (PAYLOAD.printer_slots || []);
  var fils = (PAYLOAD.filaments || []);
  var suggested = (PAYLOAD.suggested || []);

  function findPrinter(pid) {
    for (var idx = 0; idx < printersList.length; idx++) {
      if (String(printersList[idx].id) === String(pid)) return printersList[idx];
    }
    return printersList[0];
  }

  function rgbStr(rgb) {
    if (!rgb || rgb.length < 3) return "#777777";
    return "rgb(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ")";
  }
  function textOnRgb(rgb) {
    if (!rgb || rgb.length < 3) return "#ffffff";
    var luma = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2];
    return luma > 155 ? "#141416" : "#ffffff";
  }

  document.getElementById("jobName").textContent = PAYLOAD.name || "Impressão";

  var badgeEl = document.getElementById("printerBadge");
  var printerSelEl = document.getElementById("printerSelect");
  var printerWarnEl = document.getElementById("printerWarn");
  var btnStartEl = document.getElementById("btnStart");
  if (printersList.length > 1) {
    badgeEl.style.display = "none";
    printerSelEl.style.display = "block";
    printersList.forEach(function (pr) {
      var opt = document.createElement("option");
      opt.value = String(pr.id);
      var statusTag = !pr.online ? " (Offline)" : (pr.busy ? " (Imprimindo)" : " (Online)");
      opt.textContent = (pr.name || "Impressora") + statusTag;
      printerSelEl.appendChild(opt);
    });
    printerSelEl.value = String(activePrinterId);
  } else {
    badgeEl.textContent = "for " + (PAYLOAD.printer_name || "Anycubic Kobra X");
  }

  if (PAYLOAD.thumbnail) {
    var img = document.getElementById("thumbImg");
    img.src = PAYLOAD.thumbnail;
    img.style.display = "block";
    document.getElementById("thumbEmpty").style.display = "none";
  }

  var hasStats = false;
  if (PAYLOAD.time_str) {
    document.getElementById("statTime").innerHTML = "<span>Tempo:</span> " + PAYLOAD.time_str;
    hasStats = true;
  }
  var matParts = [];
  if (PAYLOAD.weight_g != null) matParts.push(String(PAYLOAD.weight_g).replace(".", ",") + " g");
  if (PAYLOAD.length_m != null) matParts.push(String(PAYLOAD.length_m).replace(".", ",") + " m");
  if (matParts.length) {
    document.getElementById("statMat").innerHTML = "<span>Filamento:</span> " + matParts.join(" / ");
    hasStats = true;
  }
  if (PAYLOAD.purge_g != null && Number(PAYLOAD.purge_g) > 0) {
    var lang = (PAYLOAD.prefs && PAYLOAD.prefs.language) || "pt";
    var PURGE_I18N = {
      pt: ["Purga est.:", "trocas", "Total:"],
      en: ["Est. purge:", "swaps", "Total:"],
      es: ["Purga est.:", "cambios", "Total:"],
      de: ["Gesch. Spülung:", "Wechsel", "Gesamt:"],
      fr: ["Purge est. :", "chang.", "Total :"],
      it: ["Spurgo st.:", "cambi", "Totale:"],
      zh: ["预估冲刷：", "次换色", "总计："],
      ru: ["Оцен. продувка:", "смен", "Итого:"],
      ja: ["推定パージ:", "回切替", "合計:"]
    };
    var pi = PURGE_I18N[lang] || PURGE_I18N.en;
    var pgStr = "+" + String(PAYLOAD.purge_g).replace(".", ",") + " g";
    var tcStr = PAYLOAD.toolchanges ? (" (" + PAYLOAD.toolchanges + " " + pi[1] + ")") : "";
    var totStr = (PAYLOAD.weight_g != null)
      ? (" · " + pi[2] + " " + String((Number(PAYLOAD.weight_g) + Number(PAYLOAD.purge_g)).toFixed(1)).replace(".", ",") + " g")
      : "";
    var spEl = document.getElementById("statPurge");
    spEl.innerHTML = "<span>" + pi[0] + "</span> " + pgStr + tcStr + totStr;
    spEl.style.display = "";
    hasStats = true;
  }
  if (hasStats) document.getElementById("previewStats").style.display = "flex";

  if (!fils.length) {
    fils = [{ paint_index: 0, color: [140, 140, 140], material: "PLA", grams: PAYLOAD.weight_g }];
  }

  var selects = [];
  function renderForPrinter(pid) {
    var pr = findPrinter(pid);
    activePrinterId = pr.id;
    slots = pr.slots || [];
    suggested = pr.suggested || [];

    if (printerWarnEl && btnStartEl) {
      if (!pr.online) {
        printerWarnEl.textContent = (pr.name || "Esta impressora") + " está offline na Anycubic Cloud. Selecione outra impressora disponível.";
        printerWarnEl.classList.add("show");
        btnStartEl.disabled = true;
      } else if (pr.busy) {
        printerWarnEl.textContent = (pr.name || "Esta impressora") + " já está com uma impressão em andamento. Selecione outra impressora livre.";
        printerWarnEl.classList.add("show");
        btnStartEl.disabled = true;
      } else {
        printerWarnEl.textContent = "";
        printerWarnEl.classList.remove("show");
        btnStartEl.disabled = false;
      }
    }

    var strip = document.getElementById("printerStrip");
    strip.innerHTML = "";
    var hasAms = (pr.has_ams !== false) && (slots.length > 0 || PAYLOAD.has_ams !== false);
    var slotCount = hasAms ? Math.max(4, slots.length) : 0;
    for (var sIdx = 0; sIdx < slotCount; sIdx++) {
      var sl = slots[sIdx] || { index: sIdx, number: sIdx + 1, empty: true, material: "Vazio", rgb: null };
      var el = document.createElement("span");
      el.className = "mini-slot" + (sl.empty ? " empty" : "");
      el.textContent = String(sIdx + 1);
      el.title = "Canal " + (sIdx + 1) + ": " + (sl.empty ? "Vazio" : (sl.material || "PLA"));
      if (!sl.empty && sl.rgb) {
        el.style.background = rgbStr(sl.rgb);
        el.style.color = textOnRgb(sl.rgb);
      }
      strip.appendChild(el);
    }

    selects = [];
    var grid = document.getElementById("mapGrid");
    grid.innerHTML = "";
    if (!hasAms) {
      var extNote = document.createElement("div");
      extNote.style.cssText = "grid-column: 1 / -1; padding: 8px 10px; border-radius: 6px; background: var(--surface); border: 1px solid var(--border); color: var(--fg-muted); font-size: 12px;";
      extNote.textContent = "Carretel externo (sem ACE Pro conectado nesta impressora)";
      grid.appendChild(extNote);
      return;
    }
    fils.forEach(function (f, i) {
      var card = document.createElement("div");
      card.className = "map-card";

      var top = document.createElement("div");
      top.className = "map-top";
      top.style.background = rgbStr(f.color);
      top.style.color = textOnRgb(f.color);
      var gText = (f.grams != null) ? (String(f.grams).replace(".", ",") + " g") : ("T" + (f.paint_index + 1));
      top.innerHTML = "<span>" + (f.material || "PLA") + "</span><small>" + gText + "</small>";

      var bot = document.createElement("div");
      bot.className = "map-bottom";

      var sel = document.createElement("select");
      for (var k = 0; k < slotCount; k++) {
        var sl = slots[k] || { index: k, number: k + 1, empty: true, material: "Vazio", rgb: null };
        var opt = document.createElement("option");
        opt.value = String(k);
        opt.textContent = "Canal " + (k + 1) + " — " + (sl.empty ? "Vazio" : (sl.material || "PLA"));
        if (!sl.empty && sl.rgb) {
          opt.style.background = rgbStr(sl.rgb);
          opt.style.color = textOnRgb(sl.rgb);
        }
        sel.appendChild(opt);
      }
      var defSlot = (i < suggested.length) ? suggested[i] : Math.min(slotCount - 1, f.paint_index || 0);
      sel.value = String(defSlot);

      function syncSlotColor() {
        var chosen = slots[Number(sel.value)] || {};
        if (!chosen.empty && chosen.rgb) {
          var bg = rgbStr(chosen.rgb);
          var fg = textOnRgb(chosen.rgb);
          bot.style.background = bg;
          bot.style.color = fg;
          sel.style.color = fg;
          sel.style.colorScheme = (fg === "#141416") ? "light" : "dark";
        } else {
          bot.style.background = "";
          bot.style.color = "";
          sel.style.color = "";
          sel.style.colorScheme = "dark";
        }
      }
      sel.onchange = syncSlotColor;
      syncSlotColor();

      bot.appendChild(sel);
      card.appendChild(top);
      card.appendChild(bot);
      grid.appendChild(card);
      selects.push({ filament: f, select: sel });
    });
  }

  printerSelEl.onchange = function () {
    renderForPrinter(printerSelEl.value);
  };
  renderForPrinter(activePrinterId);

  var prefs = PAYLOAD.prefs || {};
  var spLang = String(prefs.language || "pt");
  var isEn = (spLang !== "pt");
  document.getElementById("chkLevel").checked = !!prefs.auto_leveling;
  document.getElementById("chkRes").checked = !!prefs.vibration_compensation;
  document.getElementById("chkTimelapse").checked = !!prefs.camera_timelapse;
  document.getElementById("chkFlow").checked = !!prefs.flow_calibration;
  document.getElementById("chkConfirm").checked = prefs.confirm_before_print !== false;
  if (document.getElementById("chkSaveCloud")) document.getElementById("chkSaveCloud").checked = !!prefs.save_to_cloud;

  if (isEn) {
    document.title = "Start Print — Anycubic Cloud";
    var spMap = {
      "Tarefa de impressão:": "Print task:",
      "Sem miniatura 3D no G-code": "No 3D thumbnail in G-code",
      "Mapeamento de filamentos": "Filament mapping",
      "Pré-impressão e calibração": "Pre-print & calibration",
      "Nivelamento da mesa": "Bed Leveling",
      "Compensação de Ressonância": "Resonance Compensation",
      "Calibração de Fluxo": "Flow Calibration",
      "Sempre abrir esta tela ao imprimir": "Always open this dialog when printing",
      "Manter arquivo na nuvem (cota 2 GB)": "Keep file in cloud (2 GB quota)",
      "Cancelar": "Cancel",
      "Iniciar impressão": "Start Print",
      "Tempo:": "Time:",
      "Filamento:": "Filament:",
      "Carretel externo (sem ACE Pro conectado nesta impressora)": "External spool (no ACE Pro connected on this printer)"
    };
    var spExtra = {"es": {"Tarefa de impressão:": "Tarea de impresión:", "Sem miniatura 3D no G-code": "Sin miniatura 3D en G-code", "Mapeamento de filamentos": "Mapeo de filamentos", "Pré-impressão e calibração": "Preimpresión y calibración", "Nivelamento da mesa": "Nivelación de cama", "Compensação de Ressonância": "Compensación de resonancia", "Calibração de Fluxo": "Calibración de flujo", "Sempre abrir esta tela ao imprimir": "Abrir siempre esta ventana al imprimir", "Manter arquivo na nuvem (cota 2 GB)": "Guardar en la nube (cuota 2 GB)", "Cancelar": "Cancelar", "Iniciar impressão": "Iniciar impresión", "Tempo:": "Tiempo:", "Filamento:": "Filamento:", "Carretel externo (sem ACE Pro conectado nesta impressora)": "Carrete externo (sin ACE Pro conectado)"}, "de": {"Tarefa de impressão:": "Druckauftrag:", "Sem miniatura 3D no G-code": "Kein 3D-Vorschaubild im G-Code", "Mapeamento de filamentos": "Filament-Zuordnung", "Pré-impressão e calibração": "Vorbereitung & Kalibrierung", "Nivelamento da mesa": "Bettnivellierung", "Compensação de Ressonância": "Resonanzkompensation", "Calibração de Fluxo": "Flusskalibrierung", "Sempre abrir esta tela ao imprimir": "Dialog beim Drucken immer öffnen", "Manter arquivo na nuvem (cota 2 GB)": "In der Cloud behalten (2 GB)", "Cancelar": "Abbrechen", "Iniciar impressão": "Druck starten", "Tempo:": "Zeit:", "Filamento:": "Filament:", "Carretel externo (sem ACE Pro conectado nesta impressora)": "Externe Spule (kein ACE Pro verbunden)"}, "fr": {"Tarefa de impressão:": "Tâche d'impression :", "Sem miniatura 3D no G-code": "Pas de miniature 3D dans le G-code", "Mapeamento de filamentos": "Correspondance des filaments", "Pré-impressão e calibração": "Pré-impression et calibration", "Nivelamento da mesa": "Nivellement du plateau", "Compensação de Ressonância": "Compensation de résonance", "Calibração de Fluxo": "Calibration du débit", "Sempre abrir esta tela ao imprimir": "Toujours ouvrir avant d'imprimer", "Manter arquivo na nuvem (cota 2 GB)": "Garder dans le cloud (quota 2 Go)", "Cancelar": "Annuler", "Iniciar impressão": "Démarrer l'impression", "Tempo:": "Temps :", "Filamento:": "Filament :", "Carretel externo (sem ACE Pro conectado nesta impressora)": "Bobine externe (aucun ACE Pro connecté)"}, "it": {"Tarefa de impressão:": "Lavoro di stampa:", "Sem miniatura 3D no G-code": "Nessuna anteprima 3D nel G-code", "Mapeamento de filamentos": "Mappatura filamenti", "Pré-impressão e calibração": "Pre-stampa e calibrazione", "Nivelamento da mesa": "Livellamento piatto", "Compensação de Ressonância": "Compensazione risonanza", "Calibração de Fluxo": "Calibrazione flusso", "Sempre abrir esta tela ao imprimir": "Apri sempre questa finestra", "Manter arquivo na nuvem (cota 2 GB)": "Mantieni nel cloud (quota 2 GB)", "Cancelar": "Annulla", "Iniciar impressão": "Avvia stampa", "Tempo:": "Tempo:", "Filamento:": "Filamento:", "Carretel externo (sem ACE Pro conectado nesta impressora)": "Bobina esterna (nessun ACE Pro connesso)"}, "zh": {"Tarefa de impressão:": "打印任务：", "Sem miniatura 3D no G-code": "G-code 中无 3D 缩略图", "Mapeamento de filamentos": "耗材映射", "Pré-impressão e calibração": "打印前校准", "Nivelamento da mesa": "自动调平", "Compensação de Ressonância": "共振补偿", "Calibração de Fluxo": "流量校准", "Sempre abrir esta tela ao imprimir": "打印时始终打开此窗口", "Manter arquivo na nuvem (cota 2 GB)": "保留在云端（2 GB 额度）", "Cancelar": "取消", "Iniciar impressão": "开始打印", "Tempo:": "时间：", "Filamento:": "耗材：", "Carretel externo (sem ACE Pro conectado nesta impressora)": "外置料盘（未连接 ACE Pro）"}, "ru": {"Tarefa de impressão:": "Задание печати:", "Sem miniatura 3D no G-code": "Нет 3D-превью в G-code", "Mapeamento de filamentos": "Назначение филаментов", "Pré-impressão e calibração": "Подготовка и калибровка", "Nivelamento da mesa": "Автоуровень стола", "Compensação de Ressonância": "Компенсация резонанса", "Calibração de Fluxo": "Калибровка потока", "Sempre abrir esta tela ao imprimir": "Всегда открывать перед печатью", "Manter arquivo na nuvem (cota 2 GB)": "Сохранить в облаке (2 ГБ)", "Cancelar": "Отмена", "Iniciar impressão": "Начать печать", "Tempo:": "Время:", "Filamento:": "Филамент:", "Carretel externo (sem ACE Pro conectado nesta impressora)": "Внешняя катушка (ACE Pro не подключён)"}, "ja": {"Tarefa de impressão:": "印刷タスク:", "Sem miniatura 3D no G-code": "G-codeに3Dサムネイルなし", "Mapeamento de filamentos": "フィラメント割当", "Pré-impressão e calibração": "印刷前キャリブレーション", "Nivelamento da mesa": "ベッドレベリング", "Compensação de Ressonância": "共振補正", "Calibração de Fluxo": "フローキャリブレーション", "Sempre abrir esta tela ao imprimir": "印刷時に常にこの画面を開く", "Manter arquivo na nuvem (cota 2 GB)": "クラウドに保存 (2 GB枠)", "Cancelar": "キャンセル", "Iniciar impressão": "印刷開始", "Tempo:": "時間:", "Filamento:": "フィラメント:", "Carretel externo (sem ACE Pro conectado nesta impressora)": "外部スプール (ACE Pro未接続)"}};
    if (spExtra[spLang]) { Object.keys(spExtra[spLang]).forEach(function(k){ spMap[k] = spExtra[spLang][k]; }); }
    function applyStartPrintEn() {
      var w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
      var n;
      while ((n = w.nextNode())) {
        if (!n.parentElement || n.parentElement.tagName === "SCRIPT" || n.parentElement.tagName === "STYLE") continue;
        var v = n.nodeValue || "";
        var tr = v.trim();
        if (!tr) continue;
        var chWord = ({es:"Canal",de:"Kanal",fr:"Canal",it:"Canale",zh:"通道",ru:"Канал",ja:"チャンネル"})[spLang] || "Channel";
        var emptyWord = ({es:"Vacío",de:"Leer",fr:"Vide",it:"Vuoto",zh:"空",ru:"Пусто",ja:"空"})[spLang] || "Empty";
        if (spMap[tr]) {
          n.nodeValue = v.replace(tr, spMap[tr]);
        } else if (/^Canal\\s+\\d+\\s+—\\s+/.test(tr)) {
          n.nodeValue = v.replace(tr, tr.replace(/^Canal\\s+/, chWord + " ").replace(/—\\s+Vazio$/, "— " + emptyWord));
        } else if (tr.indexOf(" (Imprimindo)") >= 0) {
          n.nodeValue = v.replace(" (Imprimindo)", " (Printing)");
        } else if (tr.indexOf("está offline na Anycubic Cloud") >= 0) {
          n.nodeValue = "This printer is offline on Anycubic Cloud. Select another available printer.";
        } else if (tr.indexOf("já está com uma impressão em andamento") >= 0) {
          n.nodeValue = "This printer already has a print in progress. Select another idle printer.";
        }
      }
      var titleMap = {
        "Escolher impressora de destino": "Choose target printer",
        "Canais carregados na impressora": "Loaded filament channels on printer",
        "Se desmarcado, o arquivo é temporário e não ocupa a cota de 2 GB da nuvem Anycubic": "If unchecked, the file is temporary and does not count toward your 2 GB Anycubic Cloud storage quota."
      };
      document.querySelectorAll("[title]").forEach(function (el) {
        var t = el.getAttribute("title") || "";
        if (titleMap[t]) {
          el.setAttribute("title", titleMap[t]);
        } else if (/^Canal\\s+\\d+:/.test(t)) {
          var chW = ({es:"Canal",de:"Kanal",fr:"Canal",it:"Canale",zh:"通道",ru:"Канал",ja:"チャンネル"})[spLang] || "Channel";
          var empW = ({es:"Vacío",de:"Leer",fr:"Vide",it:"Vuoto",zh:"空",ru:"Пусто",ja:"空"})[spLang] || "Empty";
          el.setAttribute("title", t.replace(/^Canal\\s+/, chW + " ").replace(/:\\s+Vazio$/, ": " + empW));
        }
      });
    }
    applyStartPrintEn();
    var origPrinterChange = printerSelEl.onchange;
    printerSelEl.onchange = function () {
      if (origPrinterChange) origPrinterChange();
      applyStartPrintEn();
    };
  }

  document.getElementById("btnCancel").onclick = function () {
    orca.submit({ action: "cancel" });
  };
  document.getElementById("btnStart").onclick = function () {
    var mapping = selects.map(function (entry) {
      var f = entry.filament;
      var amsIdx = Number(entry.select.value) || 0;
      var sl = slots[amsIdx] || {};
      var pRgb = f.color || [140, 140, 140];
      var aRgb = (!sl.empty && sl.rgb) ? sl.rgb : pRgb;
      return {
        paint_index: Number(f.paint_index) || 0,
        ams_index: amsIdx,
        paint_color: [pRgb[0], pRgb[1], pRgb[2], 255],
        ams_color: [aRgb[0], aRgb[1], aRgb[2], 255],
        material_type: (!sl.empty && sl.material) ? sl.material : (f.material || "PLA")
      };
    });
    orca.submit({
      action: "start",
      file_id: PAYLOAD.file_id,
      printer_id: activePrinterId,
      auto_leveling: document.getElementById("chkLevel").checked,
      vibration_compensation: document.getElementById("chkRes").checked,
      camera_timelapse: document.getElementById("chkTimelapse").checked,
      flow_calibration: document.getElementById("chkFlow").checked,
      confirm_before_print: document.getElementById("chkConfirm").checked,
      save_to_cloud: document.getElementById("chkSaveCloud") ? document.getElementById("chkSaveCloud").checked : false,
      ams_box_mapping: mapping
    });
  };
})();
</script>
</body>
</html>
"""

# ============================================================================
# Printer selection flow (shared by the dashboard picker and the script)
# ============================================================================

def list_printers():
    """The account's FDM printers as small, page-safe dicts."""
    out = []
    for printer in get_printers():
        out.append({
            "id": printer.get("id"),
            "name": printer.get("name") or "Printer",
            "model": printer.get("model") or str(printer.get("machine_type") or ""),
            "online": printer.get("device_status") == 1,
        })
    return out


def select_printer_by_id(printer_id):
    """Re-fetch the chosen printer and persist it. Returns the full record or None."""
    if printer_id is None:
        return None
    for printer in get_printers():
        pid = printer.get("id")
        if pid is not None and str(pid) == str(printer_id):
            select_printer(printer)
            return printer
    return None


def start_monitoring_for_selection():
    """Connect, or reconnect, MQTT after a printer selection."""
    with STATE.lock:
        service = STATE.mqtt_service
    if service is not None and service.running:
        service.stop()
    return start_monitoring()


def _auto_setup_once():
    """Select the account's only printer and start monitoring."""
    with STATE.lock:
        if not STATE.is_logged_in():
            return False, ""
        printer = dict(STATE.printer or {})

    try:
        printers = list_printers()
    except Exception as exc:
        if not printer.get("id"):
            return False, "Could not load printers: %s" % exc
        printers = None

    if printers is not None:
        ids = [item.get("id") for item in printers]
        if len(printers) == 1 and printer.get("id") != ids[0]:
            chosen = select_printer_by_id(ids[0])
            if chosen is None:
                return False, "That printer is no longer on this account."
            printer = chosen
            STATE.set_notice("Selected %s." % (chosen.get("name") or "printer"))
        elif printer.get("id") not in ids:
            select_printer({})
            printer = {}
            if len(printers) > 1:
                return False, ""

    if not printer.get("id"):
        return False, ""
    return start_monitoring()


_auto_setup_lock = threading.Lock()
_auto_setup_thread = None


def auto_setup_async():
    """Run auto-setup on a worker thread so page callbacks stay responsive."""
    global _auto_setup_thread
    with STATE.lock:
        if not STATE.is_logged_in():
            return False
    with _auto_setup_lock:
        if _auto_setup_thread is not None and _auto_setup_thread.is_alive():
            return False

        def worker():
            global _auto_setup_thread
            try:
                ok, message = _auto_setup_once()
                if message:
                    STATE.set_notice(message, error=not ok)
            except Exception as exc:
                STATE.set_notice("Auto-connect failed: %s" % exc, error=True)
            finally:
                with _auto_setup_lock:
                    _auto_setup_thread = None

        _auto_setup_thread = threading.Thread(
            target=worker, name="anycubic-auto-setup", daemon=True)
        _auto_setup_thread.start()
    return True


# ============================================================================
# Async login (never block the UI thread)
# ============================================================================

_login_lock = threading.Lock()
_login_in_flight = False


def login_async(token: str) -> bool:
    """Exchange the token on a worker thread; result lands in STATE.notice."""
    global _login_in_flight
    with _login_lock:
        if _login_in_flight:
            return False
        _login_in_flight = True

    def worker():
        global _login_in_flight
        try:
            ok, message = login_with_rs256(token)
            STATE.set_notice(message, error=not ok, persistent=not ok)
            if ok:
                auto_setup_async()
        except Exception as exc:
            STATE.set_notice("Login failed: %s" % exc, error=True, persistent=True)
        finally:
            with _login_lock:
                _login_in_flight = False

    threading.Thread(target=worker, name="anycubic-login", daemon=True).start()
    return True


# Only one upload at a time: the cloud locks storage per file and the UI has a
# single progress panel.
# (Defined with the bridge, before build_status, so both paths share the lock.)


# ============================================================================
# Capabilities
# ============================================================================

def _show_start_print_dialog(pending, page=None):
    """Open native OrcaSlicer popup to map filament slots and pre-print calibrations."""
    global _start_print_win_ref
    if not isinstance(pending, dict) or not pending.get("file_id"):
        return False
    try:
        ui = orca.host.ui
    except Exception:
        return False

    def _notify_page(msg_obj=None):
        p = page or _active_page_ref
        if p is None:
            return
        try:
            if msg_obj is None:
                p._post_status()
            else:
                p.post_message(msg_obj)
        except Exception:
            pass

    if _start_print_win_ref is not None:
        try:
            if getattr(_start_print_win_ref, "is_open", lambda: False)():
                _start_print_win_ref.close()
        except Exception:
            pass

    with STATE.lock:
        printer = dict(STATE.printer or {})
    fil_info = _extract_filaments(printer, {})
    printer_slots = fil_info.get("slots") or []
    meta = pending.get("meta") if isinstance(pending.get("meta"), dict) else {}
    gcode_fils = meta.get("filaments") or []
    suggested = _suggest_slot_mapping(gcode_fils, printer_slots)
    prefs = _get_wb_print_prefs()

    # Fetch all FDM printers and active projects so the dialog shows live status
    # and can auto-select an available printer when the current one is printing.
    printers_payload = []
    try:
        all_printers = get_printers()
    except Exception:
        all_printers = []
    try:
        all_projects = get_projects()
    except Exception:
        all_projects = None
    for pr in all_printers:
        p_slots = (_extract_filaments(pr, {}) or {}).get("slots") or []
        p_online = pr.get("device_status") == 1
        p_busy = _print_in_progress(pr, projects=all_projects) if p_online else False
        p_has_ams = bool(pr.get("multi_color_box") or pr.get("color") or p_slots)
        printers_payload.append({
            "id": pr.get("id"),
            "name": pr.get("name") or pr.get("model") or "Anycubic Printer",
            "model": pr.get("model") or "",
            "online": p_online,
            "busy": p_busy,
            "has_ams": p_has_ams,
            "slots": p_slots,
            "suggested": _suggest_slot_mapping(gcode_fils, p_slots) if p_has_ams else [],
        })
    if not printers_payload and printer.get("id"):
        p_online = printer.get("device_status") == 1
        p_has_ams = bool(printer.get("multi_color_box") or printer.get("color") or printer_slots)
        printers_payload.append({
            "id": printer.get("id"),
            "name": printer.get("name") or printer.get("model") or "Anycubic Printer",
            "model": printer.get("model") or "",
            "online": p_online,
            "busy": _print_in_progress(printer, projects=all_projects) if p_online else False,
            "has_ams": p_has_ams,
            "slots": printer_slots,
            "suggested": suggested if p_has_ams else [],
        })

    default_pid = pending.get("printer_id") or printer.get("id")
    default_entry = None
    for entry in printers_payload:
        if default_pid is not None and str(entry.get("id")) == str(default_pid):
            default_entry = entry
            break
    # If the current dashboard printer is busy or offline, auto-pick the first online idle printer
    if default_entry is None or (not default_entry.get("online")) or default_entry.get("busy"):
        for entry in printers_payload:
            if entry.get("online") and not entry.get("busy"):
                default_entry = entry
                break
    if default_entry is not None:
        default_pid = default_entry.get("id")
        default_name = default_entry.get("name") or "Anycubic Kobra X"
        default_slots = default_entry.get("slots") or printer_slots
        default_suggested = default_entry.get("suggested") or suggested
    else:
        default_name = pending.get("printer_name") or printer.get("name") or "Anycubic Kobra X"
        default_slots = printer_slots
        default_suggested = suggested

    payload = {
        "file_id": pending.get("file_id"),
        "name": pending.get("name") or "",
        "printer_id": default_pid,
        "printer_name": default_name,
        "thumbnail": meta.get("thumbnail") or "",
        "time_str": meta.get("time_str") or "",
        "weight_g": meta.get("weight_g"),
        "length_m": meta.get("length_m"),
        "purge_g": meta.get("purge_g"),
        "toolchanges": meta.get("toolchanges") or 0,
        "filaments": gcode_fils,
        "printer_slots": default_slots,
        "suggested": default_suggested,
        "printers": printers_payload,
        "prefs": {
            "auto_leveling": bool(prefs.get("auto_leveling")),
            "vibration_compensation": bool(prefs.get("vibration_compensation")),
            "camera_timelapse": bool(prefs.get("camera_timelapse")),
            "flow_calibration": bool(prefs.get("flow_calibration")),
            "confirm_before_print": prefs.get("confirm_before_print", True) is not False,
            "save_to_cloud": bool(prefs.get("save_to_cloud", False)),
            "language": str(prefs.get("language") or "pt"),
        },
    }
    # Escape </script> safely inside inline JS JSON literal
    payload_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    dialog_html = START_PRINT_DIALOG_HTML.replace("__START_PRINT_PAYLOAD__", payload_json)

    holder = {}

    def on_submit(res):
        win = holder.get("window")
        if win is not None:
            try:
                win.close()
            except Exception:
                pass
        if not isinstance(res, dict):
            return
        action = res.get("action")
        if action != "start":
            STATE.clear_pending_print()
            STATE.set_notice("Impressão cancelada antes do início.")
            _notify_page()
            return

        # Persist all pre-print & modal preferences immediately on submit
        _get_wb_print_prefs()
        with _wb_prefs_lock:
            for k in (
                "auto_leveling",
                "vibration_compensation",
                "camera_timelapse",
                "flow_calibration",
                "confirm_before_print",
                "save_to_cloud",
            ):
                if k in res:
                    _wb_print_prefs[k] = bool(res[k])
            _save_wb_print_prefs_locked()

        STATE.clear_pending_print()
        STATE.set_notice("Enviando comando para iniciar impressão...")
        _notify_page()

        def worker():
            chosen_pid = res.get("printer_id") or pending.get("printer_id")
            with STATE.lock:
                cur_pid = (STATE.printer or {}).get("id")
                cam_was_on = STATE.camera_state in ("starting", "connecting", "viewing", "live")
            if chosen_pid is not None and str(chosen_pid) != str(cur_pid):
                if cam_was_on:
                    try:
                        webcam_stop()
                    except Exception:
                        pass
                    _notify_page({"type": "webcam", "state": "idle"})
                try:
                    stop_monitoring()
                except Exception:
                    pass
                try:
                    switched = select_printer_by_id(chosen_pid)
                    if switched is not None:
                        start_monitoring_for_selection()
                        _notify_page()
                except Exception:
                    pass
            ok, msg = start_print(
                res.get("file_id") or pending.get("file_id"),
                printer_id=chosen_pid,
                options={
                    "file_name": pending.get("name") or "",
                    "auto_leveling": bool(res.get("auto_leveling")),
                    "vibration_compensation": bool(res.get("vibration_compensation")),
                    "camera_timelapse": bool(res.get("camera_timelapse")),
                    "flow_calibration": bool(res.get("flow_calibration")),
                    "save_to_cloud": bool(res.get("save_to_cloud", False)),
                    "ams_box_mapping": res.get("ams_box_mapping") or [],
                },
            )
            STATE.set_notice(msg, error=not ok)
            if ok:
                time.sleep(1.5)
                refresh_printer(force=True)
                refresh_project(force=True)
                _notify_page()
                time.sleep(3.0)
                refresh_project(force=True)
            _notify_page()

        threading.Thread(target=worker, name="anycubic-start-print", daemon=True).start()

    try:
        _lang = str(prefs.get("language") or "pt")
        _win_titles = {
            "pt": "Iniciar impressão — Anycubic Cloud",
            "en": "Start Print — Anycubic Cloud",
            "es": "Iniciar impresión — Anycubic Cloud",
            "de": "Druck starten — Anycubic Cloud",
            "fr": "Démarrer l'impression — Anycubic Cloud",
            "it": "Avvia stampa — Anycubic Cloud",
            "zh": "开始打印 — Anycubic Cloud",
            "ru": "Начать печать — Anycubic Cloud",
            "ja": "印刷開始 — Anycubic Cloud",
        }
        win_title = _win_titles.get(_lang, "Start Print — Anycubic Cloud")
        kwargs = {
            "html": dialog_html,
            "title": win_title,
            "width": 560,
            "height": 610,
            "on_submit": on_submit,
        }
        if hasattr(ui, "WINDOW_MODELESS"):
            kwargs["style"] = ui.WINDOW_MODELESS
        holder["window"] = ui.create_window(**kwargs)
        _start_print_win_ref = holder["window"]
        return True
    except Exception as exc:
        STATE.set_notice("Não foi possível abrir a janela Iniciar impressão: %s" % exc, error=True)
        return False


class AnycubicCloudPage(orca.pages.PagesPluginCapabilityBase):
    """Main-window 'Anycubic Cloud' tab: live printer dashboard."""

    _config_synced = False

    def get_name(self):
        return "Anycubic Cloud"

    def get_ui(self):
        return DASHBOARD_HTML

    # ---- configuration (Config tab) ---------------------------------------

    def get_default_config(self):
        return {
            "rs256_token": "",
            "email": "",
            "logged_in": False,
            "watch_dir": "",
        }

    def has_config_ui(self):
        return True

    def get_config_ui(self):
        return CONFIG_UI_HTML

    # ---- page messages -----------------------------------------------------

    def on_message(self, data):
        global _active_page_ref
        _active_page_ref = self
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                return
        if not isinstance(data, dict):
            return

        kind = data.get("type")

        if kind == "poll":
            self._sync_config_token()
            try:
                self._sync_bridge_key()
            except Exception:
                pass
            try:
                start_bridge()
            except Exception:
                pass
            if not getattr(self, "_auto_update_started", False):
                self._auto_update_started = True
                try:
                    check_for_updates_async(manual=False, delay=2.0, on_done=self._post_status)
                except Exception:
                    pass
            if WATCH_BACKGROUND:
                try:
                    ensure_watch_thread()
                except Exception:
                    pass
            refresh_printer()
            refresh_project()
            pending = STATE.claim_pending_popup()
            if pending is not None:
                self._open_start_print_window(pending)
            self._post_status()
            return

        if kind == "wb_open_start_dialog":
            pending = STATE.get_pending_print()
            if pending is not None:
                self._open_start_print_window(pending)
            return

        if kind == "wb_cancel_pending_print":
            STATE.clear_pending_print()
            STATE.set_notice("Impressão pendente cancelada.")
            self._post_status()
            return

        if kind == "wb_check_update":
            check_for_updates_async(manual=True, on_done=self._post_status)
            return

        if kind == "wb_autodetect_login":
            def _auto_detect_worker():
                is_en = str(_get_wb_print_prefs().get("language") or "pt") == "en"
                tok = _find_anycubic_log_token()
                if not tok:
                    STATE.set_notice(
                        "Token not found in Anycubic Slicer Next logs. Open Anycubic Slicer Next, sign in, and try again (or paste the token in the box)."
                        if is_en else
                        "Token não encontrado nos logs do Anycubic Slicer Next. Abra o Anycubic Slicer Next, faça login e tente novamente (ou cole o token no campo).",
                        error=True,
                        persistent=True,
                    )
                    self._post_status()
                    return
                STATE.set_notice(
                    "Token detected! Signing in to Anycubic Cloud..."
                    if is_en else
                    "Token detectado! Conectando à Anycubic Cloud..."
                )
                self._post_status()
                login_async(tok)
            threading.Thread(target=_auto_detect_worker, name="anycubic-autodetect-login", daemon=True).start()
            return

        if kind == "wb_login_token":
            tok = str(data.get("token") or "").strip()
            if tok:
                is_en = str(_get_wb_print_prefs().get("language") or "pt") == "en"
                STATE.set_notice("Signing in to Anycubic Cloud..." if is_en else "Conectando à Anycubic Cloud...")
                self._post_status()
                login_async(tok)
            return

        if kind == "select_printer":
            self._list_printers_async()
            return

        if kind == "pick_printer":
            printer_id = data.get("id")
            if printer_id is not None:
                self._pick_printer_async(printer_id)
            return

        if kind == "refresh_files":
            self._post_files(force=True)
            return

        if kind == "set_watch_dir":
            self._set_watch_dir(data.get("path") or "")
            return

        if kind == "upload":
            self._upload_async(data.get("path") or "", bool(data.get("start")))
            return

        if kind in ("pause_print", "resume_print", "stop_print"):
            action = kind.split("_", 1)[0]
            if data.get("confirm") is not True:
                STATE.set_notice(
                    "%s requires confirmation. Nothing was sent." % CONTROL_VERBS[action],
                    error=True,
                )
                self._post_status()
                return
            self._control_async(action)
            return

        if kind in ("webcam_start", "webcam_reconnect"):
            self._webcam_async()
            return

        if kind in ("webcam_stop", "webcam_failed"):
            self._webcam_stop_async()
            return

        if kind == "webcam_agora_offer":
            sdp = data.get("sdp") or ""
            if not sdp:
                self.post_message({
                    "type": "webcam",
                    "state": "error",
                    "error": "The dashboard did not send a camera offer.",
                })
                return
            ok, message = webcam_agora_offer(sdp)
            if not ok:
                self.post_message({
                    "type": "webcam",
                    "state": "error",
                    "error": message,
                })
            return

        if kind == "webcam_agora_frame":
            webcam_agora_feed(data.get("data") or "")
            return

        if kind == "webcam_viewing":
            webcam_mark_viewing()
            self._post_status()
            return

        if kind in ("wb_move_axis", "wb_unlock_motors", "wb_set_temp", "wb_set_fan", "wb_set_speed", "wb_set_light", "wb_extruder", "wb_set_slot", "wb_refresh_all", "wb_set_print_prefs", "wb_list_files", "wb_print_saved_file", "wb_delete_saved_file", "wb_query_skip_objects", "wb_skip_objects"):
            self._wb_command_async(kind, data)
            return

    # ---- start print confirmation dialog (UI thread) -----------------------

    def _open_start_print_window(self, pending):
        _show_start_print_dialog(pending, page=self)


    # ---- async work (on_message runs on the UI thread: never block it) ------

    def _wb_command_async(self, kind, data):
        page = self

        def worker():
            try:
                if kind == "wb_refresh_all":
                    with STATE.lock:
                        wanted = (STATE.printer or {}).get("id")
                    if wanted:
                        try:
                            _send_wb_order(1206, use_project=False)
                        except Exception:
                            pass
                        for item in get_printers():
                            if item.get("id") is not None and wanted is not None and str(item.get("id")) == str(wanted):
                                select_printer(item)
                                break
                        projects = get_projects()
                        active = find_active_project(projects, wanted)
                        with STATE.lock:
                            STATE.project = dict(active) if active else None
                            STATE.project_ts = _now()
                            STATE.project_error = ""
                            need_mqtt = not STATE.mqtt_connected
                        if need_mqtt:
                            start_monitoring_for_selection()
                        ok, msg = True, "Dados atualizados da Anycubic Cloud."
                    else:
                        ok, msg = False, "Nenhuma impressora selecionada."
                elif kind == "wb_move_axis":
                    ok, msg = wb_move_axis(data.get("axis", 4), data.get("move_type", 2), data.get("distance", 0))
                elif kind == "wb_unlock_motors":
                    ok, msg = wb_unlock_motors()
                elif kind == "wb_set_temp":
                    ok, msg = wb_set_temperature(data.get("nozzle"), data.get("bed"))
                elif kind == "wb_set_fan":
                    ok, msg = wb_set_fan(data.get("pct", 0))
                elif kind == "wb_set_speed":
                    ok, msg = wb_set_speed_mode(data.get("mode", 2))
                elif kind == "wb_set_light":
                    ok, msg = wb_set_light(bool(data.get("on")))
                elif kind == "wb_extruder":
                    ok, msg = wb_extruder(data.get("action"), data.get("slot", 0))
                elif kind == "wb_set_slot":
                    ok, msg = wb_set_slot(data.get("slot", 0), data.get("rgb"), data.get("material", "PLA"))
                elif kind == "wb_set_print_prefs":
                    ok, msg = wb_set_print_prefs(data)
                elif kind == "wb_list_files":
                    ok, msg = wb_list_files(data.get("source", "local"))
                elif kind == "wb_print_saved_file":
                    ok, msg = wb_print_saved_file(
                        data.get("source", "local"),
                        filename=data.get("filename", ""),
                        file_id=data.get("file_id"),
                        filepath=data.get("filepath", ""),
                        options=data.get("options"),
                    )
                elif kind == "wb_delete_saved_file":
                    ok, msg = wb_delete_saved_file(
                        data.get("source", "local"),
                        filename=data.get("filename", ""),
                        file_id=data.get("file_id"),
                        filepath=data.get("filepath", ""),
                    )
                elif kind == "wb_query_skip_objects":
                    ok, msg = wb_query_skip_objects()
                elif kind == "wb_skip_objects":
                    ok, msg = wb_skip_objects(data.get("parts") or [])
                else:
                    ok, msg = False, "Comando desconhecido."
            except Exception as exc:
                ok, msg = False, "Erro no comando: %s" % exc
            # Do not flash banner/toast on every routine jog/temp/fan/light/list click unless it fails
            if (not ok) or kind not in ("wb_move_axis", "wb_set_fan", "wb_set_light", "wb_list_files", "wb_query_skip_objects"):
                STATE.set_notice(msg, error=not ok)
            # Push immediate optimistic update to the UI before any delayed cloud refresh
            try:
                page._post_status()
            except Exception:
                pass
            if ok and kind in ("wb_extruder", "wb_set_temp", "wb_set_slot"):
                time.sleep(1.5)
                refresh_printer(force=True)
                try:
                    page._post_status()
                except Exception:
                    pass

        threading.Thread(target=worker, name="anycubic-wb-cmd", daemon=True).start()

    def _webcam_async(self):
        """Open the camera on a worker thread, then hand the viewer config to the page."""
        page = self

        def worker():
            try:
                ok, message, config = webcam_start(page)
            except Exception as exc:
                ok, message, config = False, "Camera failed: %s" % exc, None
            if ok and config:
                try:
                    payload = {
                        "type": "webcam",
                        "state": "ready",
                        "mode": config.get("mode", "kvs"),
                        "first_frame_timeout": config.get(
                            "first_frame_timeout",
                            int(CAMERA_FIRST_FRAME_TIMEOUT * 1000)),
                        "message": message,
                    }
                    if payload["mode"] == "kvs":
                        payload["wss_url"] = config["wss_url"]
                        payload["ice_servers"] = config["ice_servers"]
                        payload["expires_in"] = config["expires_in"]
                    page.post_message(payload)
                except Exception:
                    pass
            else:
                STATE.set_notice(message, error=True)
                try:
                    page.post_message({
                        "type": "webcam",
                        "state": "error",
                        "error": message,
                    })
                except Exception:
                    pass
            try:
                page._post_status()
            except Exception:
                pass

        threading.Thread(
            target=worker, name="anycubic-webcam", daemon=True).start()

    def _webcam_stop_async(self):
        page = self

        def worker():
            try:
                webcam_stop()
            except Exception:
                pass
            try:
                page._post_status()
            except Exception:
                pass

        threading.Thread(
            target=worker, name="anycubic-webcam-stop", daemon=True).start()

    def _list_printers_async(self):
        page = self

        def worker():
            try:
                items = list_printers()
                page.post_message({"type": "printers", "items": items})
            except Exception as exc:
                page.post_message({"type": "printers", "items": [],
                                   "error": "Could not load printers: %s" % exc})

        threading.Thread(target=worker, name="anycubic-printers", daemon=True).start()

    def _pick_printer_async(self, printer_id):
        page = self

        def worker():
            with STATE.lock:
                prev_id = (STATE.printer or {}).get("id")
                cam_was_on = STATE.camera_state in ("starting", "connecting", "viewing", "live")
            switched_device = (prev_id is None) or (str(prev_id) != str(printer_id))
            if cam_was_on or switched_device:
                try:
                    webcam_stop()
                except Exception:
                    pass
                try:
                    page.post_message({"type": "webcam", "state": "idle"})
                except Exception:
                    pass
            if switched_device:
                try:
                    stop_monitoring()
                except Exception:
                    pass
            try:
                printer = select_printer_by_id(printer_id)
            except Exception as exc:
                page.post_message({"type": "printers", "items": [],
                                   "error": "Could not load printers: %s" % exc})
                return
            if printer is None:
                page.post_message({"type": "printers", "items": [],
                                   "error": "That printer is no longer on this account."})
                return
            name = printer.get("name") or "printer"
            ok, message = start_monitoring_for_selection()
            STATE.set_notice("Selected %s. %s" % (name, message), error=not ok)
            page.post_message({"type": "printers", "items": [], "closed": True})
            page._post_status()
            if cam_was_on and ok and printer.get("device_status") == 1:
                page._webcam_async()

        threading.Thread(target=worker, name="anycubic-pick", daemon=True).start()

    def _post_files(self, force=False):
        try:
            if WATCH_BACKGROUND:
                if force:
                    request_watch_refresh(force=True)
                watch = watch_snapshot()
                items, error = watch["files"], watch["error"]
            else:
                items, error = watch_files(force=force)
                watch = watch_snapshot()
            self.post_message({
                "type": "files",
                "items": items,
                "dir": watch["path"],
                "error": error,
                "allowed": watch["allowed"],
                "scanning": watch["scanning"],
                "stalled": watch["stalled"],
                "status": watch["status"],
                "scan_age": watch["scan_age"],
            })
        except Exception:
            pass

    def _upload_async(self, path, start):
        """Upload (and optionally print) on a worker thread."""
        global _upload_in_flight

        with _upload_lock:
            if _upload_in_flight:
                STATE.set_notice("An upload is already in progress.", error=True)
                self._post_status()
                return
            _upload_in_flight = True

        page = self
        name = os.path.basename(path or "") or "file"

        def progress(phase, percent):
            upload = STATE.patch_upload(
                name=name, phase=phase, percent=round(percent, 1),
                done=False, ok=None, message="", file_id=None,
            )
            try:
                page.post_message(dict(upload, type="upload"))
            except Exception:
                pass

        def finish(ok, message, phase, file_id=None, percent=100):
            STATE.patch_upload(
                name=name, phase=phase, percent=percent, done=True,
                ok=bool(ok), message=message, file_id=file_id,
            )
            STATE.set_notice(message, error=not ok)
            try:
                page.post_message({
                    "type": "upload", "name": name, "phase": phase,
                    "percent": percent, "done": True, "ok": bool(ok),
                    "message": message, "file_id": file_id,
                })
                page.post_message(build_status())
            except Exception:
                pass

        def worker():
            global _upload_in_flight
            try:
                if start:
                    ok, message = print_preflight(refresh=True)
                    if not ok:
                        finish(False, message, "error", percent=0)
                        return

                result = upload_gcode(path, progress)
                file_id = result["file_id"]
                if not start:
                    finish(
                        True,
                        "Uploaded %s to Anycubic Cloud (file #%s)." % (result["name"], file_id),
                        "done", file_id=file_id,
                    )
                    return

                STATE.patch_upload(name=result["name"], phase="start", percent=100, done=False)
                try:
                    page.post_message({
                        "type": "upload", "name": result["name"], "phase": "start",
                        "percent": 100, "done": False,
                    })
                except Exception:
                    pass

                ok, message = start_print(file_id)
                if ok:
                    finish(
                        True,
                        "Uploaded %s and started printing (cloud file #%s). %s" % (
                            result["name"], file_id, message),
                        "done", file_id=file_id,
                    )
                else:
                    finish(
                        False,
                        "Uploaded %s (cloud file #%s), but the print did not start: %s" % (
                            result["name"], file_id, message),
                        "error", file_id=file_id,
                    )
            except UploadError as exc:
                finish(False, "Could not upload %s: %s" % (name, exc), "error", percent=0)
            except Exception as exc:
                finish(False, "Upload failed: %s" % exc, "error", percent=0)
            finally:
                with _upload_lock:
                    _upload_in_flight = False

        threading.Thread(target=worker, name="anycubic-upload", daemon=True).start()

    def _control_async(self, action):
        """Send a pause/resume/stop order on a worker thread."""
        page = self

        def worker():
            try:
                ok, message = control_print(action, confirmed=True)
            except Exception as exc:
                ok = False
                message = "%s failed: %s" % (CONTROL_VERBS.get(action, "Control"), exc)
            STATE.set_notice(message, error=not ok)
            try:
                page.post_message(build_status())
            except Exception:
                pass

        threading.Thread(
            target=worker, name="anycubic-control", daemon=True).start()

    def _post_status(self):
        try:
            self.post_message(build_status())
        except Exception:
            pass

    def _set_watch_dir(self, value):
        """Validate, persist and activate a folder chosen in the dashboard."""
        path, error = _normalize_watch_dir(value)
        if error:
            ok, message = False, error
        else:
            try:
                raw = self.get_config()
                if isinstance(raw, dict):
                    config = dict(raw)
                else:
                    config = json.loads(raw or "{}")
                    if not isinstance(config, dict):
                        config = {}
            except Exception:
                config = {}
            config["watch_dir"] = path
            try:
                self.save_config(json.dumps(config))
            except Exception as exc:
                ok, message = False, "Could not save the watch folder: %s" % exc
            else:
                with STATE.lock:
                    changed = STATE.watch_dir != path
                    STATE.watch_dir = path
                STATE.save()
                request_watch_refresh(force=True)
                ok = True
                message = (
                    "Watch folder changed to %s." % path if changed
                    else "The watch folder is already %s." % path)

        STATE.set_notice(message, error=not ok)
        try:
            self.post_message({
                "type": "watch_config",
                "ok": ok,
                "message": message,
                "path": path,
            })
        except Exception:
            pass
        self._post_status()

    def _read_page_config(self) -> dict:
        try:
            raw = self.get_config()
            if isinstance(raw, dict):
                return dict(raw)
            parsed = json.loads(raw or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _write_page_config(self, config: dict) -> bool:
        try:
            self.save_config(json.dumps(config))
            return True
        except TypeError:
            try:
                self.save_config(config)
                return True
            except Exception:
                return False
        except Exception:
            return False

    def _sync_config_token(self):
        """Keep the Config tab and persistent OrcaSlicer cap_config in sync with
        STATE and wb_prefs so Orca Cloud updates never lose login or preferences.
        """
        global _wb_prefs_dirty_for_config, _wb_prefs_loaded_from_disk
        prev_storage = _resolved_storage_dir
        cur_storage = _get_data_dir()
        reloaded = False
        try:
            if prev_storage is None and cur_storage != PLUGIN_DIR:
                STATE._load()
                reloaded = True
            elif STATE.reload_if_changed():
                reloaded = True
            if reloaded:
                self._config_synced = False
        except Exception:
            pass

        config = self._read_page_config()

        # Restore wb_prefs from OrcaSlicer's persistent cap_config after a plugin update
        _get_wb_print_prefs()
        saved_prefs = config.get("wb_prefs")
        if not _wb_prefs_loaded_from_disk and isinstance(saved_prefs, dict) and saved_prefs:
            with _wb_prefs_lock:
                for k in _wb_print_prefs:
                    if k in saved_prefs:
                        _wb_print_prefs[k] = saved_prefs[k]
                _save_wb_print_prefs_locked()
                _wb_prefs_dirty_for_config = False

        watch_dir = config.get("watch_dir")
        if isinstance(watch_dir, str):
            wanted = watch_dir.strip() or DEFAULT_WATCH_DIR
            with STATE.lock:
                changed = STATE.watch_dir != wanted
                STATE.watch_dir = wanted
            if changed:
                STATE.save()
                request_watch_refresh(force=True)

        # If state.json was wiped by an Orca Cloud update, restore active session & printer from cap_config
        if not STATE.is_logged_in():
            saved_wb_tok = str(config.get("workbench_token") or "").strip()
            saved_exp = _as_int(config.get("token_exp")) or 0
            if saved_wb_tok and (saved_exp == 0 or _now() < saved_exp - 60):
                with STATE.lock:
                    STATE.workbench_token = saved_wb_tok
                    STATE.token_exp = saved_exp
                    STATE.email = str(config.get("email") or STATE.email or "")
                    STATE.rs256_token = str(config.get("rs256_token") or STATE.rs256_token or "")
                    if not STATE.printer and isinstance(config.get("printer"), dict) and config["printer"].get("id"):
                        STATE.printer = dict(config["printer"])
                STATE.save()
                reloaded = True

        if STATE.is_logged_in():
            with STATE.lock:
                if not STATE.printer and isinstance(config.get("printer"), dict) and config["printer"].get("id"):
                    STATE.printer = dict(config["printer"])
                    reloaded = True
            if not self._config_synced or _wb_prefs_dirty_for_config:
                self._config_synced = True
                _wb_prefs_dirty_for_config = False
                self._update_config_after_login()
            if reloaded:
                auto_setup_async()
            return

        if _wb_prefs_dirty_for_config:
            _wb_prefs_dirty_for_config = False
            config["wb_prefs"] = dict(_wb_print_prefs or {})
            self._write_page_config(config)

        self._config_synced = False
        if config.get("logged_in"):
            config["logged_in"] = False
            self._write_page_config(config)

        token = (config.get("rs256_token") or "").strip()
        if not token:
            return

        token_sha = _sha256(token)
        with STATE.lock:
            if STATE.failed_token_sha == token_sha:
                return
            STATE.failed_token_sha = token_sha
        STATE.save()
        login_async(token)

    def _sync_bridge_key(self):
        """Keep the bridge API key stable across plugin updates."""
        config = self._read_page_config()
        stored = str(config.get("bridge_api_key") or "").strip()
        with STATE.lock:
            current = STATE.bridge_api_key
        key = stored or current or _derive_bridge_api_key()

        if key != current:
            with STATE.lock:
                STATE.bridge_api_key = key
            STATE.save()
        if key != stored:
            config["bridge_api_key"] = key
            self._write_page_config(config)
        with BRIDGE.lock:
            server = BRIDGE.server
        if server is not None and getattr(server, "api_key", "") != key:
            _apply_bridge_api_key(key)

    def _update_config_after_login(self):
        with STATE.lock:
            email = STATE.email or ""
            rs256 = STATE.rs256_token or ""
            wb_tok = STATE.workbench_token or ""
            tok_exp = STATE.token_exp or 0
            printer = dict(STATE.printer) if isinstance(STATE.printer, dict) and STATE.printer.get("id") else None
        prefs_snap = dict(_wb_print_prefs) if isinstance(_wb_print_prefs, dict) else {}
        config = self._read_page_config()
        changed = False
        desired = {
            "email": email,
            "logged_in": True,
        }
        if rs256:
            desired["rs256_token"] = rs256
        if wb_tok:
            desired["workbench_token"] = wb_tok
            desired["token_exp"] = tok_exp
        if printer is not None:
            desired["printer"] = printer
        if prefs_snap:
            desired["wb_prefs"] = prefs_snap
        for k, v in desired.items():
            if config.get(k) != v:
                config[k] = v
                changed = True
        if changed:
            self._write_page_config(config)

    # ---- lifecycle ---------------------------------------------------------

    def on_load(self):
        global _active_page_ref
        _active_page_ref = self
        # Re-sync the Config tab with whatever session was cached on disk. Safe here:
        # the signed-out path hands the HTTP call to a worker thread.
        self._config_synced = False
        try:
            self._sync_config_token()
        except Exception:
            pass
        try:
            auto_setup_async()
        except Exception:
            pass
        try:
            request_watch_refresh(force=True)
        except Exception:
            pass
        try:
            self._sync_bridge_key()
        except Exception:
            pass
        try:
            start_bridge()
        except Exception:
            pass
        try:
            check_for_updates_async(manual=False, delay=4.0, on_done=self._post_status)
        except Exception:
            pass
        try:
            self._post_status()
        except Exception:
            pass

    def on_unload(self):
        global _active_page_ref
        if _active_page_ref is self:
            _active_page_ref = None
        # Close the camera before disconnecting MQTT: stopCapture needs the
        # broker, and order 1002 needs HTTP. Publish stopCapture synchronously
        # (paho only queues it) so the printer stops pushing even if the
        # interpreter exits before the cleanup thread finishes.
        try:
            with STATE.lock:
                service = STATE.mqtt_service
                camera_on = STATE.camera_state in (
                    "starting", "connecting", "live")
            with _webcam_lock:
                mode = (_webcam_session or {}).get("mode", "kvs")
            if camera_on and mode == "kvs" and service is not None \
                    and service.running:
                service.publish_video("stopCapture")
        except Exception:
            pass

        def worker():
            try:
                webcam_stop()
            except Exception:
                pass
            try:
                stop_monitoring()
            except Exception:
                pass

        threading.Thread(
            target=worker, name="anycubic-unload", daemon=True).start()
        try:
            stop_watch_thread()
        except Exception:
            pass
        try:
            stop_bridge()
        except Exception:
            pass


class AnycubicLoginScript(orca.script.ScriptPluginCapabilityBase):
    """Plugins dialog -> Run -> paste RS256 token."""

    def get_name(self):
        return "Anycubic Login"

    def execute(self):
        ui = orca.host.ui
        # Always open the window so the user can re-login if the cloud rejected
        # the cached workbench token (code 10001). The window will show which
        # account is currently cached so the user knows what to do.
        cached_email = ""
        with STATE.lock:
            cached_email = STATE.email or ""

        # Try to auto-detect token from logs BEFORE opening the dialog
        detected_token = _find_anycubic_log_token()

        holder = {}

        def on_submit(data):
            if not isinstance(data, dict):
                return
            token = (data.get("token") or "").strip()
            window = holder.get("window")
            if window is not None:
                try:
                    window.close()
                except Exception:
                    pass
            if token:
                login_async(token)

        try:
            # Pass detected token and cached email to dialog
            dialog_html = LOGIN_DIALOG_HTML
            if cached_email:
                # Inject the cached email so the user sees which account is currently cached
                inject = 'document.getElementById("cachedAccount").textContent = "Cached account: " + %s;' % json.dumps(cached_email)
                dialog_html = dialog_html.replace(
                    'document.getElementById("token").focus();',
                    inject + '\n      document.getElementById("token").focus();'
                )
            if detected_token:
                # Inject the token into the HTML before the script runs
                inject = 'document.getElementById("token").value = %s; showToast("Token auto-detected from logs.");' % json.dumps(detected_token)
                dialog_html = dialog_html.replace(
                    'document.getElementById("token").focus();',
                    inject + '\n      document.getElementById("token").focus();'
                )

            holder["window"] = ui.create_window(
                html=dialog_html,
                title="Anycubic Cloud Login",
                width=680,
                height=470,
                on_submit=on_submit,
            )
        except Exception as exc:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError,
                "Could not open the login window: %s" % exc,
            )

        return orca.ExecutionResult.success(
            message="Paste your RS256 token in the login window that just opened." + (" (Auto-detected from logs)" if detected_token else ""),
        )


class AnycubicSelectPrinterScript(orca.script.ScriptPluginCapabilityBase):
    def get_name(self):
        return "Select Printer"

    def execute(self):
        if not STATE.is_logged_in():
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError,
                "Sign in first: paste your token in the Config tab, then press Save.",
            )
        try:
            printers = list_printers()
        except Exception as exc:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError,
                "Could not load printers: %s" % exc,
            )
        if not printers:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError,
                "No FDM printers found on this Anycubic account.",
            )
        if len(printers) > 1:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError,
                "This account has %d printers. Open the 'Anycubic Cloud' tab and use "
                "'Select printer' to choose one." % len(printers),
            )

        printer = select_printer_by_id(printers[0]["id"])
        if printer is None:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError,
                "That printer is no longer on this account.",
            )
        name = printer.get("name") or "printer"
        ok, message = start_monitoring_for_selection()
        text = "Selected %s. %s" % (name, message)
        if not ok:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, text)
        return orca.ExecutionResult.success(message=text)


# ============================================================================
# Registration
# ============================================================================

@orca.plugin
class AnycubicCloudPlugin(orca.base):
    def register_capabilities(self):
        # Token auto-detect reads Anycubic Slicer Next logs, which live outside
        # the watch folders. Declare them so the host prompts once at load
        # instead of denying the read silently.
        log_dir = _anycubic_log_dir()
        fs_read = list(WATCH_PERMISSIONS)
        if log_dir:
            fs_read.extend([log_dir, os.path.join(log_dir, "*")])
        try:
            orca.request_permissions(
                fs_read=fs_read,
                network_http=[
                    "https://cloud-universe.anycubic.com",
                    "https://workbentch.s3.us-east-2.amazonaws.com",
                    "https://workbench.s3.us-east-2.amazonaws.com",
                    "https://raw.githubusercontent.com",
                ] + KVS_HTTP_PERMISSIONS + AGORA_AP_HTTP_PERMISSIONS,
                # Canonical https://host grants already cover raw sockets to these
                # hosts on every port. The MQTT tuple is kept because earlier
                # releases already persisted it, so upgrading does not ask again.
                network_socket=[
                    "('', 0)",
                    "('mqtt-universe.anycubic.com', 8883)",
                    "('127.0.0.1', 5766)",
                ],
                threading=True,
            )
        except TypeError:
            # OrcaSlicer 2.5.0-alpha exposed only fs_read. It does not audit
            # network or thread access, so the filesystem grant is enough to
            # load there; beta and newer use the full declaration above.
            orca.request_permissions(fs_read=fs_read)
        orca.register_capability(AnycubicCloudPage)
        orca.register_capability(AnycubicLoginScript)
        orca.register_capability(AnycubicSelectPrinterScript)
