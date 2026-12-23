#!/usr/bin/env python3
"""Local backend for Xiaomi Redmi 13C Linux Desk Control Panel (1600x720 Wayland kiosk).
Bridges:
  - Home Assistant REST + WebSocket (lights, favorite presets, TV, weather, System Monitor, media players)
  - Linux PC Agent (PC online detection, OpenRGB sync, MPRIS Now Playing, KDE clean shutdown)
  - Local hardware (smooth backlight ramp, SC89890H battery limiter state, Wi-Fi SSID, Wake-on-LAN)
"""
import base64
import json
import mimetypes
import os
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ENV_FILE = os.environ.get("GALE_ENV_FILE", "/etc/gale-panel.env")
SERVICES_FILE = "/etc/gale-panel-services.json"
BATTERY_FILE = "/run/gale-battery.json"
STATIC_DIR = os.environ.get("GALE_STATIC_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))
BACKLIGHT_DIR = os.environ.get("GALE_BACKLIGHT_DIR", "/sys/class/backlight/14014000.dsi.0")
HOST = "0.0.0.0"
PORT = 8080
ALERT_ALLOWED_IPS = None  # Populated from CFG below


def load_env():
    cfg = {}
    if os.path.isfile(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip().strip("\"'")
    return cfg


CFG = load_env()
HA_URL = CFG.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = CFG.get("HA_TOKEN", "")
PC_IP = CFG.get("PC_IP", "192.168.1.20")
PC_MAC = CFG.get("PC_MAC", "00:00:00:00:00:00")
PC_LABEL = CFG.get("PC_LABEL", "Linux PC")
PC_AGENT_URLS = [u.strip().rstrip("/") for u in CFG.get("PC_AGENT_URLS", "http://192.168.1.20:8769").split(",") if u.strip()]
PC_AGENT_TOKEN = CFG.get("PC_AGENT_TOKEN", "")
SERVER_PROBE_URL = CFG.get("SERVER_PROBE_URL", "http://192.168.1.10:38769").rstrip("/")
WOL_BROADCAST = CFG.get("WOL_BROADCAST", "192.168.1.255")
ALERT_ALLOWED_IPS = set(
    ip.strip() for ip in CFG.get("ALERT_ALLOWED_IPS", "127.0.0.1,::1,192.168.1.10,192.168.1.20").split(",") if ip.strip()
)

# Home Assistant Entity IDs (customize in .env)
HA_LIGHT_MAIN = CFG.get("HA_LIGHT_MAIN", "light.room_lights")
HA_LIGHT_STRIP = CFG.get("HA_LIGHT_STRIP", "light.room_led_strip")
HA_TV_ENTITY = CFG.get("HA_TV_ENTITY", "media_player.bedroom_tv")
HA_WEATHER_ENTITY = CFG.get("HA_WEATHER_ENTITY", "weather.forecast_home")
HA_CPU_TEMP_SENSOR = CFG.get("HA_CPU_TEMP_SENSOR", "sensor.server_cpu_temperature")
HA_SERVER_MEDIA_PLAYER = CFG.get("HA_SERVER_MEDIA_PLAYER", "media_player.server")
HA_SERVER_FAV_BUTTON = CFG.get("HA_SERVER_FAV_BUTTON", "button.server_favorite_track")
HA_PRIORITY_MEDIA_PLAYERS = [
    e.strip() for e in CFG.get(
        "HA_PRIORITY_MEDIA_PLAYERS",
        f"{HA_SERVER_MEDIA_PLAYER},{HA_TV_ENTITY}"
    ).split(",") if e.strip()
]

DEFAULT_PRESETS = [
    [255, 254, 250],
    [255, 0, 0],
    [174, 0, 255],
    [255, 12, 8],
    [255, 0, 68],
]

state_lock = threading.Lock()
STATE = {
    "ha_connected": False,
    "pc_online": False,
    "pc_agent_url": None,
    "sync_pc_rgb": True,
    "lights": {
        "on": False,
        "rgb": [255, 0, 68],
        "brightness": 255,
        "strip_on": False,
        "presets": DEFAULT_PRESETS,
    },
    "tv": {
        "state": "unavailable",
        "on": False,
        "volume": 0.15,
        "muted": False,
        "app": "",
    },
    "weather": {
        "condition": "partlycloudy",
        "temp": None,
        "humidity": None,
        "wind": None,
    },
    "server": {
        "cpu_temp": None,
        "cpu_pct": None,
        "ram_pct": None,
        "disk_pct": None,
        "net_in": None,
        "net_out": None,
        "net_in_unit": "KB/s",
        "net_out_unit": "KB/s",
        "has_sysmon": False,
    },
    "services": [],
    "server_audio": {"volume": 20, "muted": False, "bass": True},
    "pc_telemetry": None,
    "pc_audio": {"hyperx_muted": False, "altec_muted": False, "mic_muted": False, "output_mode": "both"},
    "alert": None,
    "media": None,
    "battery": {"capacity": 55, "voltage_mv": 3900, "current_ma": 0, "guard_mode": "bypass_limited", "usb_power": True},
    "wifi": {"ssid": "", "connected": False},
    "brightness_pct": 85,
    "ts": 0,
}

# --- Smooth Backlight Controller ---
_bl_lock = threading.Lock()
_bl_target = 1740
_bl_max = 2047
try:
    with open(f"{BACKLIGHT_DIR}/max_brightness") as f:
        _bl_max = int(f.read().strip())
except Exception:
    pass


def _bl_get():
    try:
        with open(f"{BACKLIGHT_DIR}/brightness") as f:
            return int(f.read().strip())
    except Exception:
        return 1740


def _bl_set_raw(val):
    val = max(0, min(_bl_max, int(val)))
    try:
        with open(f"{BACKLIGHT_DIR}/brightness", "w") as f:
            f.write(str(val))
    except Exception:
        pass


_bl_ramp_id = 0


def set_backlight_smooth(pct: float, duration_ms: int = 280):
    global _bl_ramp_id, _bl_target
    pct = max(0.0, min(100.0, float(pct)))
    target = int(round((pct / 100.0) * _bl_max))
    if pct > 0 and target < 40:
        target = 40
    with _bl_lock:
        _bl_ramp_id += 1
        my_id = _bl_ramp_id
        _bl_target = target

    def _ramp():
        start = _bl_get()
        if start == target or duration_ms <= 0:
            _bl_set_raw(target)
            return
        steps = max(8, duration_ms // 16)
        for i in range(1, steps + 1):
            with _bl_lock:
                if my_id != _bl_ramp_id:
                    return
            # Ease-out cubic
            t = i / steps
            eased = 1.0 - (1.0 - t) ** 3
            val = int(round(start + (target - start) * eased))
            _bl_set_raw(val)
            time.sleep(duration_ms / 1000.0 / steps)

    threading.Thread(target=_ramp, daemon=True).start()
    return target


TV_MACS = [m.strip() for m in CFG.get("TV_MACS", "").split(",") if m.strip()]
TV_IP = CFG.get("TV_IP", "192.168.1.30")


# --- Wake-on-LAN ---
def send_wol(mac_str: str, extra_hosts=()):
    clean = re.sub(r"[^0-9a-fA-F]", "", mac_str)
    if len(clean) != 12:
        return False
    pkt = b"\xff" * 6 + bytes.fromhex(clean) * 16
    targets = list((WOL_BROADCAST, "255.255.255.255")) + list(extra_hosts)
    for addr in targets:
        for port in (9, 7):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.sendto(pkt, (addr, port))
                s.close()
            except Exception:
                pass
    return True


# --- Home Assistant Helpers ---
def ha_request(method: str, path: str, body=None, timeout: float = 5.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{HA_URL}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {HA_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def ha_service(domain: str, service: str, data=None):
    return ha_request("POST", f"/api/services/{domain}/{service}", data or {})


def fetch_ha_favorite_colors():
    """Reads HA_LIGHT_MAIN favorite_colors from HA entity registry via WebSocket."""
    try:
        parsed = urllib.parse.urlparse(HA_URL)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8123
        s = socket.create_connection((host, port), timeout=4)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((
            f"GET /api/websocket HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += s.recv(4096)

        def ws_send(obj):
            p = json.dumps(obj).encode()
            m = os.urandom(4)
            h = bytearray([0x81])
            n = len(p)
            if n < 126:
                h.append(0x80 | n)
            elif n < 65536:
                h.append(0x80 | 126)
                h += struct.pack("!H", n)
            else:
                h.append(0x80 | 127)
                h += struct.pack("!Q", n)
            s.sendall(bytes(h) + m + bytes(b ^ m[i % 4] for i, b in enumerate(p)))

        def ws_recv():
            def exact(n):
                b = b""
                while len(b) < n:
                    c = s.recv(n - len(b))
                    if not c:
                        raise EOFError()
                    b += c
                return b
            h = exact(2)
            n = h[1] & 0x7f
            if n == 126:
                n = struct.unpack("!H", exact(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", exact(8))[0]
            return json.loads(exact(n).decode())

        ws_recv()
        ws_send({"type": "auth", "access_token": HA_TOKEN})
        if ws_recv().get("type") != "auth_ok":
            s.close()
            return None
        ws_send({"id": 1, "type": "config/entity_registry/get", "entity_id": HA_LIGHT_MAIN})
        res = ws_recv()
        s.close()
        favs = res.get("result", {}).get("options", {}).get("light", {}).get("favorite_colors", [])
        out = []
        for item in favs:
            rgb = item.get("rgb_color")
            if isinstance(rgb, list) and len(rgb) == 3:
                out.append([int(round(c)) for c in rgb])
        return out if out else None
    except Exception:
        return None


# --- PC Agent Helpers ---
def pc_agent_call(method: str, path: str, body=None, timeout: float = 2.0):
    with state_lock:
        preferred = STATE.get("pc_agent_url")
    urls = [preferred] + [u for u in PC_AGENT_URLS if u != preferred] if preferred else list(PC_AGENT_URLS)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    for base in urls:
        try:
            req = urllib.request.Request(
                f"{base}{path}",
                data=data,
                method=method,
                headers={"X-Gale-Token": PC_AGENT_TOKEN, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return base, (json.loads(raw.decode("utf-8")) if raw else {})
        except Exception:
            continue
    return None, None


def _format_server_media(raw):
    if not raw or raw.get("status") not in ("playing", "paused"):
        return None
    if not raw.get("is_active") and raw.get("status") != "playing":
        return None
    return {
        "source": "server_soloist",
        "entity_id": "soloist_servidor",
        "device_label": "Spotify · Servidor",
        "status": raw["status"],
        "title": raw.get("title") or "Reproduciendo",
        "artist": raw.get("artist") or "",
        "album": raw.get("album") or "",
        "cover": raw.get("cover") or "",
        "duration": raw.get("duration", 0),
        "position": raw.get("position", 0),
        "shuffle": bool(raw.get("shuffle", False)),
        "repeat": str(raw.get("repeat", "off")).lower(),
        "can_fav": False,
    }


def server_probe_call(method: str, path: str, body=None, timeout: float = 2.5):
    try:
        data = json.dumps(body if body is not None else {}).encode("utf-8") if method == "POST" else None
        req = urllib.request.Request(
            f"{SERVER_PROBE_URL}{path}",
            data=data,
            method=method,
            headers={"X-Gale-Token": PC_AGENT_TOKEN, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return None


def _format_pc_media(raw):
    if not raw or raw.get("status") not in ("playing", "paused"):
        return None
    st = raw["status"]
    art = raw.get("art_url", "")
    cover = f"/api/cover?src=pc&t={urllib.parse.quote(raw.get('title', '')[:24])}" if raw.get("art_local") else art
    return {
        "source": "pc",
        "entity_id": raw.get("bus_name"),
        "device_label": f"{raw.get('player_name', 'PC')} · {PC_LABEL}",
        "status": st,
        "title": raw.get("title") or "Reproduciendo",
        "artist": raw.get("artist") or "",
        "album": raw.get("album") or "",
        "cover": cover,
        "duration": raw.get("duration", 0),
        "position": raw.get("position", 0),
        "shuffle": bool(raw.get("shuffle", False)),
        "repeat": str(raw.get("repeat", "off")).lower(),
        "can_fav": False,
    }


def _parse_float(val):
    try:
        return float(val)
    except Exception:
        return None


def poll_ha_and_pc():
    last_preset_sync = 0
    last_svc_sync = 0
    last_wifi_sync = 0
    pc_media_cache = None
    pc_miss_count = 0
    pc_online_stable = False

    while True:
        now = time.time()

        # 1. Poll PC agent (with 3-miss debounce so brief network hiccups never drop Always-On Clock)
        pc_url, pc_data = pc_agent_call("GET", "/status", timeout=1.8)
        pc_telem_new = None
        pc_audio_new = None
        if pc_data is not None and bool(pc_data.get("pc_online")):
            pc_miss_count = 0
            pc_online_stable = True
            pc_media_cache = pc_data.get("media")
            pc_telem_new = pc_data.get("telemetry")
            pc_audio_new = pc_data.get("audio")
        else:
            pc_miss_count += 1
            if pc_miss_count >= 3:
                pc_online_stable = False
                pc_media_cache = None
        pc_online = pc_online_stable

        # 1b. Poll server soloist Spotify Connect + server audio volume directly
        srv_media_resp = server_probe_call("GET", "/media", timeout=1.5)
        srv_media_raw = srv_media_resp.get("media") if srv_media_resp else None
        srv_audio_raw = srv_media_resp.get("audio") if srv_media_resp else None

        # 2. Poll Home Assistant states
        ha_ok = False
        ha_states = {}
        try:
            all_states = ha_request("GET", "/api/states", timeout=4.0)
            ha_ok = True
            for s in all_states:
                ha_states[s["entity_id"]] = s
        except Exception:
            pass

        # 3. Refresh HA favorite color presets every 60s
        presets = None
        if ha_ok and (now - last_preset_sync > 60):
            presets = fetch_ha_favorite_colors()
            last_preset_sync = now

        # 4. Poll server services every 8s (real Docker + systemd probe on SERVER_PROBE_URL)
        services_res = None
        if now - last_svc_sync > 8:
            try:
                req = urllib.request.Request(
                    f"{SERVER_PROBE_URL}/services",
                    headers={"X-Gale-Token": PC_AGENT_TOKEN},
                )
                with urllib.request.urlopen(req, timeout=2.5) as r:
                    payload = json.loads(r.read().decode("utf-8"))
                services_res = payload.get("services") or []
            except Exception:
                # Fallback if probe itself is unreachable
                services_res = []
                try:
                    with open(SERVICES_FILE, "r", encoding="utf-8") as f:
                        svc_list = json.load(f)
                except Exception:
                    svc_list = []
                for item in svc_list:
                    t0 = time.monotonic()
                    ok = False
                    s = socket.socket()
                    s.settimeout(0.45)
                    try:
                        ok = (s.connect_ex((item["host"], int(item["port"]))) == 0)
                    except Exception:
                        ok = False
                    finally:
                        s.close()
                    ms = int(round((time.monotonic() - t0) * 1000))
                    services_res.append({
                        "name": item["name"],
                        "up": ok,
                        "ms": ms if ok else None,
                        "status": f"{ms} ms" if ok else "OFF",
                    })
            last_svc_sync = now

        # 5. Battery & Wi-Fi
        bat = None
        try:
            with open(BATTERY_FILE, "r", encoding="utf-8") as f:
                bat = json.load(f)
        except Exception:
            pass

        wifi_info = None
        if now - last_wifi_sync > 15:
            try:
                out = subprocess.check_output(["iwctl", "station", "wlan0", "show"], text=True, timeout=2)
                ssid = ""
                conn = False
                for line in out.splitlines():
                    if "Connected network" in line:
                        ssid = line.split("Connected network", 1)[1].strip()
                    if "State" in line and "connected" in line and "disconnected" not in line:
                        conn = True
                wifi_info = {"ssid": ssid, "connected": conn}
            except Exception:
                wifi_info = {"ssid": "", "connected": False}
            last_wifi_sync = now

        # 6. Build merged state
        with state_lock:
            STATE["ha_connected"] = ha_ok
            STATE["pc_online"] = pc_online
            STATE["pc_agent_url"] = pc_url
            STATE["ts"] = int(now)
            if pc_telem_new is not None:
                STATE["pc_telemetry"] = pc_telem_new
            elif not pc_online:
                STATE["pc_telemetry"] = None
            if pc_audio_new is not None:
                STATE["pc_audio"] = pc_audio_new
            if STATE.get("alert") and now > STATE["alert"].get("expires", 0):
                STATE["alert"] = None
            if bat:
                STATE["battery"] = bat
            if wifi_info is not None:
                STATE["wifi"] = wifi_info
            if services_res is not None:
                STATE["services"] = services_res
            if srv_audio_raw is not None:
                STATE["server_audio"] = srv_audio_raw
            if presets:
                STATE["lights"]["presets"] = presets

            if ha_ok:
                # Lights
                lh = ha_states.get(HA_LIGHT_MAIN, {})
                lha = lh.get("attributes", {})
                ls = ha_states.get(HA_LIGHT_STRIP, {})
                STATE["lights"]["on"] = (lh.get("state") == "on")
                if isinstance(lha.get("rgb_color"), list) and len(lha["rgb_color"]) == 3:
                    STATE["lights"]["rgb"] = [int(round(c)) for c in lha["rgb_color"]]
                if lha.get("brightness") is not None:
                    STATE["lights"]["brightness"] = int(lha["brightness"])
                STATE["lights"]["strip_on"] = (ls.get("state") == "on")

                # TV
                tv = ha_states.get(HA_TV_ENTITY, {})
                tva = tv.get("attributes", {})
                tv_st = tv.get("state", "unavailable")
                STATE["tv"] = {
                    "state": tv_st,
                    "on": tv_st in ("on", "playing", "paused", "idle", "buffering"),
                    "volume": float(tva.get("volume_level", 0.15) or 0.0),
                    "muted": bool(tva.get("is_volume_muted", False)),
                    "app": str(tva.get("app_name") or tva.get("app_id") or ""),
                }

                # Weather
                w = ha_states.get(HA_WEATHER_ENTITY, {})
                wa = w.get("attributes", {})
                STATE["weather"] = {
                    "condition": w.get("state", "partlycloudy"),
                    "temp": wa.get("temperature"),
                    "humidity": wa.get("humidity"),
                    "wind": wa.get("wind_speed"),
                }

                # Server metrics (existing temp + auto-detected System Monitor sensors)
                srv = STATE["server"]
                temp_s = ha_states.get(HA_CPU_TEMP_SENSOR, {})
                srv["cpu_temp"] = _parse_float(temp_s.get("state"))
                sysmon_found = False
                for eid, s in ha_states.items():
                    if not eid.startswith("sensor."):
                        continue
                    el = eid.lower()
                    val = _parse_float(s.get("state"))
                    if val is None:
                        continue
                    unit = s.get("attributes", {}).get("unit_of_measurement", "")
                    if any(k in el for k in ("system_monitor_processor_use", "processor_use", "cpu_usage", "cpu_percent")) and "%" in unit:
                        srv["cpu_pct"] = round(val, 1)
                        sysmon_found = True
                    elif any(k in el for k in ("system_monitor_memory_use_percent", "memory_use_percent", "ram_percent")) and "%" in unit:
                        srv["ram_pct"] = round(val, 1)
                        sysmon_found = True
                    elif any(k in el for k in ("system_monitor_disk_use_percent", "disk_use_percent")) and "%" in unit:
                        if srv["disk_pct"] is None or "root" in el or el.endswith("_use_percent"):
                            srv["disk_pct"] = round(val, 1)
                            sysmon_found = True
                    elif ("throughput_network_in" in el or "network_throughput_in" in el or "network_in" in el) and ("/s" in unit or "B" in unit):
                        srv["net_in"] = round(val, 2)
                        srv["net_in_unit"] = unit or "MB/s"
                        sysmon_found = True
                    elif ("throughput_network_out" in el or "network_throughput_out" in el or "network_out" in el) and ("/s" in unit or "B" in unit):
                        srv["net_out"] = round(val, 2)
                        srv["net_out_unit"] = unit or "MB/s"
                        sysmon_found = True
                srv["has_sysmon"] = sysmon_found

            # Multi-device Now Playing detection (Server Soloist + PC MPRIS + ALL HA media_players)
            # Prioritize actively 'playing', otherwise keep 'paused' / last active so user can resume!
            media_candidates = []

            sm = _format_server_media(srv_media_raw)
            if sm:
                # Active Spotify Connect on Servidor takes priority when playing or active-paused
                score = 110 if sm["status"] == "playing" else 50
                media_candidates.append((score, sm))

            if pc_media_cache and pc_media_cache.get("status") in ("playing", "paused"):
                pm = _format_pc_media(pc_media_cache)
                if pm:
                    score = 105 if pm["status"] == "playing" else 40
                    if "spotify" in (pm.get("entity_id") or "").lower():
                        score += 2
                    media_candidates.append((score, pm))

            if ha_ok:
                priority = list(HA_PRIORITY_MEDIA_PLAYERS)
                all_mps = [eid for eid in ha_states if eid.startswith("media_player.")]
                ordered = [e for e in priority if e in ha_states] + [e for e in sorted(all_mps) if e not in priority]
                for idx, eid in enumerate(ordered):
                    mp = ha_states[eid]
                    st = mp.get("state")
                    a = mp.get("attributes", {})
                    if st not in ("playing", "paused"):
                        continue
                    # Ignore stale HA "playing" state (e.g. Music Assistant stuck after session drop)
                    if st == "playing" and a.get("media_position_updated_at"):
                        try:
                            from datetime import datetime, timezone
                            upd = datetime.fromisoformat(a["media_position_updated_at"].replace("Z", "+00:00"))
                            age = (datetime.now(timezone.utc) - upd).total_seconds()
                            dur = int(a.get("media_duration") or 0)
                            if age > max(dur + 90, 600):
                                continue
                        except Exception:
                            pass
                    pic = a.get("entity_picture") or ""
                    cover = f"/api/cover?src=ha&path={urllib.parse.quote(pic)}" if pic else ""
                    norm_st = "playing" if st == "playing" else "paused"
                    score = (95 if norm_st == "playing" else 20) - idx
                    media_candidates.append((score, {
                        "source": "ha",
                        "entity_id": eid,
                        "device_label": a.get("friendly_name") or eid.split(".", 1)[1],
                        "status": norm_st,
                        "title": a.get("media_title") or a.get("app_name") or "Sin reproducción",
                        "artist": a.get("media_artist") or a.get("media_series_title") or "",
                        "album": a.get("media_album_name") or "",
                        "cover": cover,
                        "duration": int(a.get("media_duration") or 0),
                        "position": int(a.get("media_position") or 0),
                        "can_fav": (eid == HA_SERVER_MEDIA_PLAYER),
                    }))

            # Sort by score descending so actively playing always beats paused!
            media_candidates.sort(key=lambda x: x[0], reverse=True)
            STATE["media"] = media_candidates[0][1] if media_candidates else None

        time.sleep(0.45)


class PanelHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/state":
            with state_lock:
                snap = json.loads(json.dumps(STATE))
            try:
                snap["ui_ver"] = int(os.path.getmtime(os.path.join(STATIC_DIR, "index.html")))
            except Exception:
                snap["ui_ver"] = 0
            self._send_json(200, snap)
            return

        if path == "/api/media/library":
            lib = server_probe_call("GET", "/library", timeout=4.0) or {"playlists": [], "albums": []}
            self._send_json(200, lib)
            return

        if path == "/api/cover":
            qs = urllib.parse.parse_qs(parsed.query)
            src = qs.get("src", [""])[0]
            try:
                if src == "ha":
                    rel = qs.get("path", [""])[0]
                    if not rel.startswith("/"):
                        self.send_error(400)
                        return
                    req = urllib.request.Request(f"{HA_URL}{rel}", headers={"Authorization": f"Bearer {HA_TOKEN}"})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        data = r.read()
                        ct = r.headers.get("Content-Type", "image/jpeg")
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Cache-Control", "max-age=60")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                elif src == "pc":
                    with state_lock:
                        base = STATE.get("pc_agent_url") or (PC_AGENT_URLS[0] if PC_AGENT_URLS else "")
                    req = urllib.request.Request(f"{base}/art", headers={"X-Gale-Token": PC_AGENT_TOKEN})
                    with urllib.request.urlopen(req, timeout=4) as r:
                        data = r.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            except Exception:
                self.send_error(404)
                return

        # Serve static files
        if path == "/":
            path = "/index.html"
        fpath = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not fpath.startswith(STATIC_DIR) or not os.path.isfile(fpath):
            self.send_error(404)
            return
        ct, _ = mimetypes.guess_type(fpath)
        with open(fpath, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ct or "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = self._read_json()
        path = self.path

        try:
            if path == "/api/screen":
                mode = body.get("mode", "active")
                if mode == "off":
                    set_backlight_smooth(0, 380)
                elif mode == "clock":
                    set_backlight_smooth(body.get("brightness", 28), 420)
                else:
                    pct = float(body.get("brightness", STATE.get("brightness_pct", 85)))
                    with state_lock:
                        STATE["brightness_pct"] = pct
                    set_backlight_smooth(pct, 260)
                self._send_json(200, {"ok": True, "mode": mode})
                return

            if path == "/api/lights/toggle":
                with state_lock:
                    cur = STATE["lights"]["on"]
                    sync_rgb = STATE["sync_pc_rgb"]
                    rgb = list(STATE["lights"]["rgb"])
                target = not cur
                if target:
                    ha_service("script", "luces_control", {"estado": "on"})
                    try:
                        ha_service("light", "turn_on", {"entity_id": HA_LIGHT_STRIP})
                    except Exception:
                        pass
                    if sync_rgb:
                        threading.Thread(target=pc_agent_call, args=("POST", "/rgb", {"r": rgb[0], "g": rgb[1], "b": rgb[2]}), daemon=True).start()
                else:
                    ha_service("script", "luces_control", {"estado": "off"})
                    try:
                        ha_service("light", "turn_off", {"entity_id": HA_LIGHT_STRIP})
                    except Exception:
                        pass
                    if sync_rgb:
                        threading.Thread(target=pc_agent_call, args=("POST", "/rgb", {"off": True}), daemon=True).start()
                with state_lock:
                    STATE["lights"]["on"] = target
                    STATE["lights"]["strip_on"] = target
                self._send_json(200, {"ok": True, "on": target})
                return

            if path == "/api/lights/color":
                r = max(0, min(255, int(body.get("r", 255))))
                g = max(0, min(255, int(body.get("g", 255))))
                b = max(0, min(255, int(body.get("b", 255))))
                bri = body.get("brightness")
                if "sync_rgb" in body:
                    with state_lock:
                        STATE["sync_pc_rgb"] = bool(body["sync_rgb"])
                with state_lock:
                    sync_rgb = STATE["sync_pc_rgb"]
                    prev_on = STATE["lights"]["on"]
                    prev_bri = STATE["lights"]["brightness"]
                    STATE["lights"]["on"] = True
                    STATE["lights"]["rgb"] = [r, g, b]
                    if bri is not None:
                        STATE["lights"]["brightness"] = int(bri)
                payload = {"estado": "on", "rojo": r, "verde": g, "azul": b}
                if bri is not None and (not prev_on or int(bri) != int(prev_bri)):
                    payload["brillo"] = max(1, min(255, int(bri)))
                ha_service("script", "luces_control", payload)
                if sync_rgb:
                    threading.Thread(target=pc_agent_call, args=("POST", "/rgb", {"r": r, "g": g, "b": b}), daemon=True).start()
                self._send_json(200, {"ok": True, "rgb": [r, g, b]})
                return

            if path == "/api/lights/sync_rgb":
                val = bool(body.get("enabled", True))
                with state_lock:
                    STATE["sync_pc_rgb"] = val
                    rgb = list(STATE["lights"]["rgb"])
                    lon = STATE["lights"]["on"]
                # When enabled -> match current lights (or white if off); when disabled -> return peripherals to clean white
                payload_rgb = ({"r": rgb[0], "g": rgb[1], "b": rgb[2]} if lon else {"off": True}) if val else {"off": True}
                threading.Thread(
                    target=pc_agent_call,
                    args=("POST", "/rgb", payload_rgb),
                    daemon=True,
                ).start()
                self._send_json(200, {"ok": True, "sync_pc_rgb": val})
                return

            if path == "/api/tv/on":
                # Dual-path unstoppable wake: local WoL burst to all 3 TV MACs + HA script.encender_tele (WoL + WAKEUP + retry)
                def _wake_tv():
                    for _ in range(2):
                        for mac in TV_MACS:
                            send_wol(mac, extra_hosts=(TV_IP,))
                        time.sleep(0.15)
                    try:
                        ha_service("script", "encender_tele", {})
                    except Exception:
                        pass
                threading.Thread(target=_wake_tv, daemon=True).start()
                self._send_json(200, {"ok": True})
                return

            if path == "/api/tv/off":
                ha_service("script", "apagar_tele", {})
                self._send_json(200, {"ok": True})
                return

            if path in ("/api/server/volume", "/api/tv/volume"):
                act = body.get("action")
                res = server_probe_call("POST", "/volume", {"action": act}, timeout=2.5)
                if res:
                    with state_lock:
                        STATE["server_audio"] = {
                            "volume": res.get("volume", 20),
                            "muted": bool(res.get("muted", False)),
                            "bass": bool(res.get("bass", True)),
                        }
                    self._send_json(200, res)
                else:
                    self._send_json(200, {"ok": False})
                return

            if path == "/api/server/bass":
                enabled = bool(body.get("enabled", True))
                res = server_probe_call("POST", "/audio/bass", {"enabled": enabled}, timeout=2.5)
                if res:
                    with state_lock:
                        STATE["server_audio"] = {
                            "volume": res.get("volume", 20),
                            "muted": bool(res.get("muted", False)),
                            "bass": bool(res.get("bass", enabled)),
                        }
                    self._send_json(200, res)
                else:
                    self._send_json(200, {"ok": False})
                return

            if path == "/api/media/play_uri":
                uri = str(body.get("uri", "")).strip()
                target = str(body.get("target", "server")).lower()
                fresh = None
                if target == "pc":
                    _, pc_res = pc_agent_call("POST", "/media/play_uri", {"uri": uri}, timeout=6.0)
                    fresh = _format_pc_media(pc_res.get("media")) if pc_res else None
                else:
                    srv_res = server_probe_call("POST", "/media/play_uri", {"uri": uri}, timeout=5.0)
                    fresh = _format_server_media(srv_res.get("media")) if srv_res else None
                if fresh:
                    with state_lock:
                        STATE["media"] = fresh
                self._send_json(200, {"ok": True, "target": target, "media": fresh})
                return

            if path == "/api/pc/wake":
                send_wol(PC_MAC)
                try:
                    ha_service("script", "encender_pc", {})
                except Exception:
                    pass
                self._send_json(200, {"ok": True})
                return

            if path == "/api/pc/poweroff":
                _, res = pc_agent_call("POST", "/poweroff", {}, timeout=3.0)
                self._send_json(200, {"ok": res is not None})
                return

            if path == "/api/pc/suspend":
                _, res = pc_agent_call("POST", "/suspend", {}, timeout=3.0)
                self._send_json(200, {"ok": res is not None})
                return

            if path == "/api/pc/audio":
                mode = str(body.get("mode", ""))
                _, res = pc_agent_call("POST", "/audio/mode", {"mode": mode}, timeout=2.5)
                if res and res.get("audio"):
                    with state_lock:
                        STATE["pc_audio"] = res["audio"]
                self._send_json(200, res or {"ok": False})
                return

            if path == "/api/pc/macro":
                name = str(body.get("name", ""))
                _, res = pc_agent_call("POST", f"/macro/{name}", {}, timeout=2.5)
                self._send_json(200, res or {"ok": False})
                return

            if path == "/api/alert":
                ip = self.client_address[0]
                if ip.startswith("::ffff:"):
                    ip = ip[7:]
                if ip not in ALERT_ALLOWED_IPS and not ip.startswith("172."):
                    self.send_error(403)
                    return
                if isinstance(body.get("monitor"), dict) and isinstance(body.get("heartbeat"), dict):
                    mon_name = body["monitor"].get("name", "Servicio")
                    hb_status = body["heartbeat"].get("status")
                    hb_msg = str(body["heartbeat"].get("msg") or "")[:60]
                    if hb_status == 0:
                        title = f"CAÍDO: {mon_name}" + (f" ({hb_msg})" if hb_msg else "")
                        level = "danger"
                        dur = 20
                    else:
                        title = f"RECUPERADO: {mon_name}"
                        level = "info"
                        dur = 10
                else:
                    t = str(body.get("title") or body.get("msg") or "Alerta")
                    b = str(body.get("body") or "")
                    title = (f"{t} — {b}" if b else t)[:110]
                    level = str(body.get("level", "danger"))
                    dur = max(3, min(30, int(body.get("duration") or body.get("ttl") or 12)))
                with state_lock:
                    STATE["alert"] = {"id": int(time.time() * 1000), "title": title, "level": level, "expires": time.time() + dur}
                set_backlight_smooth(92, 180)
                self._send_json(200, {"ok": True})
                return

            if path == "/api/media/action":
                act = body.get("action")
                if act == "play_favorites":
                    # If PC is ON -> try Spotify PC first; if PC fails/hung or OFF -> fallback to native soloist-servidor!
                    with state_lock:
                        pc_on = STATE.get("pc_online", False)
                    if pc_on:
                        _, pc_res = pc_agent_call("POST", "/media/play_spotify", {}, timeout=5.0)
                        if pc_res and pc_res.get("ok"):
                            fresh = _format_pc_media(pc_res.get("media"))
                            if fresh:
                                with state_lock:
                                    STATE["media"] = fresh
                            self._send_json(200, {"ok": True, "target": "pc_spotify", "media": fresh})
                            return
                    srv_res = server_probe_call("POST", "/media/play_favorites", timeout=6.0)
                    fresh = _format_server_media(srv_res.get("media")) if srv_res else None
                    if fresh:
                        with state_lock:
                            STATE["media"] = fresh
                    self._send_json(200, {"ok": bool(srv_res and srv_res.get("ok")), "target": "server_soloist", "media": fresh})
                    return
                with state_lock:
                    media = STATE.get("media")
                    pc_on = STATE.get("pc_online", False)
                    if media and act == "play_pause":
                        media["status"] = "paused" if media.get("status") == "playing" else "playing"
                fresh_media = None
                if media and media["source"] == "server_soloist":
                    srv_res = server_probe_call("POST", f"/media/{act}", timeout=3.0)
                    fresh_media = _format_server_media(srv_res.get("media")) if srv_res else None
                    if fresh_media:
                        with state_lock:
                            STATE["media"] = fresh_media
                elif media and media["source"] == "pc":
                    _, pc_res = pc_agent_call("POST", f"/media/{act}", {}, timeout=3.0)
                    fresh_media = _format_pc_media(pc_res.get("media")) if pc_res else None
                    if fresh_media:
                        with state_lock:
                            STATE["media"] = fresh_media
                elif not media and act == "play_pause":
                    pc_ok = False
                    if pc_on:
                        _, pc_res = pc_agent_call("POST", "/media/play_spotify", {}, timeout=5.0)
                        if pc_res and pc_res.get("ok"):
                            fresh_media = _format_pc_media(pc_res.get("media"))
                            pc_ok = True
                    if not pc_ok:
                        srv_res = server_probe_call("POST", "/media/play_favorites", timeout=6.0)
                        fresh_media = _format_server_media(srv_res.get("media")) if srv_res else None
                    if fresh_media:
                        with state_lock:
                            STATE["media"] = fresh_media
                elif media and media["source"] == "ha":
                    eid = media["entity_id"]
                    if eid == HA_SERVER_MEDIA_PLAYER:
                        if act == "play_pause":
                            threading.Thread(target=ha_service, args=("media_player", "media_play_pause", {"entity_id": eid}), daemon=True).start()
                        elif act == "next":
                            threading.Thread(target=ha_service, args=("script", "spotify_siguiente", {}), daemon=True).start()
                        elif act == "previous":
                            threading.Thread(target=ha_service, args=("script", "spotify_anterior", {}), daemon=True).start()
                        elif act == "favorite":
                            threading.Thread(target=ha_service, args=("button", "press", {"entity_id": HA_SERVER_FAV_BUTTON}), daemon=True).start()
                    else:
                        svc = {"play_pause": "media_play_pause", "next": "media_next_track", "previous": "media_previous_track"}.get(act)
                        if svc:
                            threading.Thread(target=ha_service, args=("media_player", svc, {"entity_id": eid}), daemon=True).start()
                self._send_json(200, {"ok": True, "media": fresh_media})
                return

            self.send_error(404)
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})


class ReusableServer(ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    threading.Thread(target=poll_ha_and_pc, daemon=True).start()
    set_backlight_smooth(85, 250)
    srv = ReusableServer((HOST, PORT), PanelHandler)
    print(f"gale-panel backend running on http://{HOST}:{PORT}", flush=True)
    srv.serve_forever()
