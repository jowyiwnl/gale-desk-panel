#!/usr/bin/env python3
"""Lightweight Linux user-session bridge for the Redmi 13C Linux Desk Panel.
Provides:
  - GET  /status           -> PC online + live MPRIS media info (Spotify, browser, etc.)
  - GET  /art              -> Local file:// cover art proxy for MPRIS
  - POST /media/{action}   -> play_pause | next | previous
  - POST /rgb              -> Sync OpenRGB devices (Glorious Model D + Keychron)
  - POST /poweroff         -> Graceful KDE session close + system poweroff
  - POST /suspend          -> System suspend
"""
import base64
import json
import os
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import dbus

HOST = "0.0.0.0"
PORT = 8769
ALLOWED_IPS = set(ip.strip() for ip in os.environ.get("GALE_ALLOWED_IPS", "127.0.0.1,::1,192.168.1.12").split(",") if ip.strip())
TOKEN_FILE = os.path.expanduser("~/.config/gale-pc-agent.token")
OPENRGB_HOST = "127.0.0.1"
OPENRGB_PORT = 6742

with open(TOKEN_FILE, "r", encoding="utf-8") as f:
    AUTH_TOKEN = f.read().strip()

_rgb_lock = threading.Lock()
_rgb_pending = None
_rgb_worker_running = False
_last_art_path = None
_last_player_bus = None

HYPERX_SINK = os.environ.get("GALE_HEADSET_SINK", "@DEFAULT_SINK@")
ALTEC_SINK = os.environ.get("GALE_SPEAKER_SINK", "@DEFAULT_SINK@")
MIC_SOURCES = tuple(s.strip() for s in os.environ.get("GALE_MIC_SOURCES", "@DEFAULT_SOURCE@").split(",") if s.strip())

_telem_lock = threading.Lock()
_telem_cache = {
    "cpu_pct": 0.0,
    "cpu_temp": None,
    "ram_pct": 0.0,
    "ram_used_gb": 0.0,
    "ram_total_gb": 0.0,
    "gpu_name": "GPU",
    "gpu_pct": 0,
    "gpu_temp": 0,
    "vram_used_mb": 0,
    "vram_total_mb": 8192,
}
_audio_cache = {
    "hyperx_muted": False,
    "altec_muted": False,
    "mic_muted": False,
    "output_mode": "both",
}
_prev_cpu = None


def _read_cpu_sample():
    with open("/proc/stat") as f:
        p = [int(x) for x in f.readline().split()[1:]]
    idle = p[3] + (p[4] if len(p) > 4 else 0)
    return sum(p), idle


def _read_cpu_temp():
    try:
        for d in sorted(os.listdir("/sys/class/hwmon")):
            p = f"/sys/class/hwmon/{d}"
            try:
                nm = open(f"{p}/name").read().strip().lower()
            except Exception:
                continue
            if nm in ("coretemp", "k10temp", "zenpower"):
                for fn in ("temp1_input", "temp2_input"):
                    tp = f"{p}/{fn}"
                    if os.path.isfile(tp):
                        return round(int(open(tp).read().strip()) / 1000.0, 1)
    except Exception:
        pass
    return None


def _pactl_muted(kind: str, name: str) -> bool:
    try:
        r = subprocess.run(
            ["pactl", f"get-{kind}-mute", name],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.2,
        )
        return "yes" in r.stdout.lower()
    except Exception:
        return False


def refresh_audio_state():
    hx = _pactl_muted("sink", HYPERX_SINK)
    al = _pactl_muted("sink", ALTEC_SINK)
    mc = _pactl_muted("source", MIC_SOURCES[0])
    if not hx and al:
        mode = "hyperx"
    elif hx and not al:
        mode = "altec"
    elif not hx and not al:
        mode = "both"
    else:
        mode = "muted"
    st = {"hyperx_muted": hx, "altec_muted": al, "mic_muted": mc, "output_mode": mode}
    with _telem_lock:
        _audio_cache.update(st)
    return st


def apply_audio_mode(mode: str):
    if mode == "hyperx":
        subprocess.run(["pactl", "set-sink-mute", HYPERX_SINK, "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
        subprocess.run(["pactl", "set-sink-mute", ALTEC_SINK, "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
    elif mode == "altec":
        subprocess.run(["pactl", "set-sink-mute", HYPERX_SINK, "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
        subprocess.run(["pactl", "set-sink-mute", ALTEC_SINK, "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
    elif mode == "both":
        subprocess.run(["pactl", "set-sink-mute", HYPERX_SINK, "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
        subprocess.run(["pactl", "set-sink-mute", ALTEC_SINK, "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
    elif mode == "toggle_mic":
        cur = _pactl_muted("source", MIC_SOURCES[0])
        nxt = "0" if cur else "1"
        for src in MIC_SOURCES:
            subprocess.run(["pactl", "set-source-mute", src, nxt], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5)
    return refresh_audio_state()


def run_pc_macro(name: str) -> bool:
    try:
        if name == "screenshot":
            subprocess.Popen(["spectacle", "-b", "-c"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        if name == "lock":
            subprocess.Popen(["loginctl", "lock-session"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        if name == "terminal":
            for term in ("konsole", "kitty", "alacritty", "ghostty", "wezterm"):
                if subprocess.run(["which", term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    subprocess.Popen([term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    return True
            return False
        if name == "spotify":
            try:
                bus = dbus.SessionBus()
                sp = _find_spotify_bus(bus)
                if sp:
                    dbus.Interface(bus.get_object(sp, "/org/mpris/MediaPlayer2"), "org.mpris.MediaPlayer2").Raise()
                    return True
            except Exception:
                pass
            subprocess.Popen(["/usr/bin/spotify"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
    except Exception:
        pass
    return False


def _telemetry_loop():
    global _prev_cpu
    while True:
        try:
            tot, idl = _read_cpu_sample()
            cpu_pct = 0.0
            if _prev_cpu is not None:
                dt = max(1, tot - _prev_cpu[0])
                di = max(0, idl - _prev_cpu[1])
                cpu_pct = round(100.0 * (dt - di) / dt, 1)
            _prev_cpu = (tot, idl)

            mem = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    mem[k] = int(v.strip().split()[0])
            mt = max(1, mem.get("MemTotal", 1))
            ma = mem.get("MemAvailable", 0)
            ram_pct = round(100.0 * (1.0 - ma / mt), 1)
            ram_used_gb = round((mt - ma) / 1048576.0, 1)
            ram_total_gb = round(mt / 1048576.0, 1)

            gpu_pct, gpu_temp, vram_u, vram_t = 0, 0, 0, 8192
            gpu_name = "GPU"
            try:
                r = subprocess.run(
                    ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=1.5,
                )
                if r.returncode == 0 and r.stdout.strip():
                    parts = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
                    if len(parts) >= 5:
                        gpu_name = parts[0].replace("NVIDIA GeForce ", "").replace(" OEM", "")
                        gpu_pct = int(float(parts[1]))
                        vram_u = int(float(parts[2]))
                        vram_t = int(float(parts[3]))
                        gpu_temp = int(round(float(parts[4])))
            except Exception:
                pass

            with _telem_lock:
                _telem_cache.update({
                    "cpu_pct": cpu_pct,
                    "cpu_temp": _read_cpu_temp(),
                    "ram_pct": ram_pct,
                    "ram_used_gb": ram_used_gb,
                    "ram_total_gb": ram_total_gb,
                    "gpu_name": gpu_name,
                    "gpu_pct": gpu_pct,
                    "gpu_temp": gpu_temp,
                    "vram_used_mb": vram_u,
                    "vram_total_mb": vram_t,
                })
            refresh_audio_state()
        except Exception:
            pass
        time.sleep(2.0)


def calibrate_peripheral_rgb(r: int, g: int, b: int) -> tuple[int, int, int]:
    """Normalize luminance and apply soft gamma curve so Keychron/Glorious LEDs match wall strips."""
    if r == 0 and g == 0 and b == 0:
        return (0, 0, 0)
    peak = max(r, g, b)
    rn, gn, bn = r / peak, g / peak, b / peak
    # Lift secondary channels (gamma < 1) so tints like pink/purple/orange don't look dark/reddish on keycaps
    gamma = 0.72
    rc = int(round((rn ** gamma) * 255))
    gc = int(round((gn ** gamma) * 255))
    bc = int(round((bn ** gamma) * 255))
    # Clean warm-white balance if near white
    if min(rn, gn, bn) > 0.85:
        rc, gc, bc = int(round(rn * 255)), int(round(gn * 245)), int(round(bn * 230))
    return (min(255, rc), min(255, gc), min(255, bc))


class OpenRGBClient:
    """Persistent zero-flicker OpenRGB SDK v3 TCP client with automatic USB hidraw self-heal."""

    def __init__(self):
        self.sock = None
        self.devices = []
        self._last_restart = 0.0

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        self.devices = []

    def _send(self, dev: int, pkt_id: int, data: bytes = b""):
        self.sock.sendall(b"ORGB" + struct.pack("<III", dev, pkt_id, len(data)) + data)

    def _recv(self) -> bytes:
        hdr = b""
        while len(hdr) < 16:
            chunk = self.sock.recv(16 - len(hdr))
            if not chunk:
                raise ConnectionError("OpenRGB server closed")
            hdr += chunk
        _, _, _, length = struct.unpack("<4sIII", hdr)
        body = b""
        while len(body) < length:
            chunk = self.sock.recv(length - len(body))
            if not chunk:
                raise ConnectionError("OpenRGB server closed mid-packet")
            body += chunk
        return body

    def _parse_dev(self, dev: int) -> dict:
        self._send(dev, 1, struct.pack("<I", 3))
        d = self._recv()
        pos = 8

        def rstr():
            nonlocal pos
            l = struct.unpack_from("<H", d, pos)[0]
            pos += 2
            st = d[pos:pos + l].decode(errors="ignore").rstrip("\x00")
            pos += l
            return st

        name, vendor, desc, ver, serial, loc = [rstr() for _ in range(6)]
        num_modes, active_mode = struct.unpack_from("<Hi", d, pos)
        pos += 6
        modes = []
        for m in range(num_modes):
            mname = rstr()
            fields = struct.unpack_from("<iIIIIIIIIIIIH", d, pos)
            pos += 50
            ncolors = fields[-1]
            cols = [struct.unpack_from("<BBBB", d, pos + 4 * c) for c in range(ncolors)]
            pos += 4 * ncolors
            modes.append({"idx": m, "name": mname, "fields": fields[:-1], "colors": cols})
        nzones = struct.unpack_from("<H", d, pos)[0]
        pos += 2
        for _ in range(nzones):
            rstr()
            _, _, _, _, mlen = struct.unpack_from("<iIIIH", d, pos)
            pos += 18 + mlen
        nleds = struct.unpack_from("<H", d, pos)[0]
        hidraw = loc.split("HID:", 1)[1].strip() if "HID:" in loc else ""
        return {
            "idx": dev,
            "name": name,
            "hidraw": hidraw,
            "modes": modes,
            "nleds": nleds,
            "mode_synced": False,
        }

    def _pack_mode(self, m: dict, bri=None, colors=None) -> bytes:
        nb = m["name"].encode() + b"\x00"
        val, flags, smin, smax, bmin, bmax, cmin, cmax, spd, cur_bri, dir_, cmode = m["fields"]
        if bri is not None:
            cur_bri = max(bmin, min(bmax, bri))
        cols = colors if colors is not None else m["colors"]
        body = (
            struct.pack("<H", len(nb))
            + nb
            + struct.pack("<iIIIIIIIIIIIH", val, flags, smin, smax, bmin, bmax, cmin, cmax, spd, cur_bri, dir_, cmode, len(cols))
        )
        for c in cols:
            body += struct.pack("<BBBB", c[0], c[1], c[2], 0)
        payload = struct.pack("<i", m["idx"]) + body
        return struct.pack("<I", len(payload) + 4) + payload

    def _hidraw_stale(self) -> bool:
        for dev in self.devices:
            p = dev.get("hidraw", "")
            if p.startswith("/dev/hidraw") and not os.path.exists(p):
                return True
        return False

    def _restart_server(self):
        now = time.monotonic()
        if now - self._last_restart < 10.0:
            return
        self._last_restart = now
        self.close()
        print("OpenRGB stale HID detected or server down; restarting openrgb-server.service", flush=True)
        subprocess.run(["systemctl", "--user", "restart", "openrgb-server.service"], timeout=10, check=False)
        time.sleep(2.2)

    def ensure_connected(self):
        if self.sock and self.devices and not self._hidraw_stale():
            return
        if self.devices and self._hidraw_stale():
            self._restart_server()
        self.close()
        try:
            self.sock = socket.create_connection((OPENRGB_HOST, OPENRGB_PORT), timeout=3)
        except Exception:
            self._restart_server()
            self.sock = socket.create_connection((OPENRGB_HOST, OPENRGB_PORT), timeout=3)
        self._send(0, 40, struct.pack("<I", 3))
        self._recv()
        self._send(0, 50, b"gale-pc-agent\x00")
        self._send(0, 0)
        cnt = struct.unpack("<I", self._recv())[0]
        self.devices = [self._parse_dev(i) for i in range(cnt)]
        if self._hidraw_stale():
            self._restart_server()
            self.sock = socket.create_connection((OPENRGB_HOST, OPENRGB_PORT), timeout=3)
            self._send(0, 40, struct.pack("<I", 3))
            self._recv()
            self._send(0, 50, b"gale-pc-agent\x00")
            self._send(0, 0)
            cnt = struct.unpack("<I", self._recv())[0]
            self.devices = [self._parse_dev(i) for i in range(cnt)]

    def set_color(self, r: int, g: int, b: int):
        for attempt in range(2):
            try:
                self.ensure_connected()
                for dev in self.devices:
                    static_m = next((m for m in dev["modes"] if m["name"].lower() == "static"), None)
                    if static_m and static_m["fields"][7] >= 1:
                        # Firmware Static mode (Keychron): lights 100% of physical keys in 1 packet!
                        self._send(dev["idx"], 1101, self._pack_mode(static_m, bri=static_m["fields"][5], colors=[(r, g, b, 0)]))
                    else:
                        # Direct/Custom LED mode (Glorious Model D)
                        custom_m = dev["modes"][0]
                        if not dev["mode_synced"]:
                            self._send(dev["idx"], 1101, self._pack_mode(custom_m, bri=custom_m["fields"][5]))
                            dev["mode_synced"] = True
                        nleds = max(1, dev["nleds"])
                        led_payload = struct.pack("<H", nleds) + struct.pack("<BBBB", r, g, b, 0) * nleds
                        self._send(dev["idx"], 1050, struct.pack("<I", len(led_payload) + 4) + led_payload)
                return
            except Exception as e:
                print(f"OpenRGB SDK attempt {attempt + 1} failed: {e}", flush=True)
                self.close()
                if attempt == 0:
                    self._restart_server()


_orgb_client = OpenRGBClient()


def _apply_rgb_worker():
    global _rgb_pending, _rgb_worker_running
    while True:
        with _rgb_lock:
            rgb = _rgb_pending
            _rgb_pending = None
            if rgb is None:
                _rgb_worker_running = False
                return
        try:
            _orgb_client.set_color(rgb[0], rgb[1], rgb[2])
        except Exception as e:
            print("OpenRGB error:", e, flush=True)


def schedule_rgb(r: int, g: int, b: int):
    global _rgb_pending, _rgb_worker_running
    with _rgb_lock:
        _rgb_pending = (r, g, b)
        if not _rgb_worker_running:
            _rgb_worker_running = True
            threading.Thread(target=_apply_rgb_worker, daemon=True).start()


def get_mpris_media():
    global _last_art_path, _last_player_bus
    try:
        bus = dbus.SessionBus()
        names = [str(n) for n in bus.list_names() if str(n).startswith("org.mpris.MediaPlayer2.")]
    except Exception:
        return None

    candidates = []
    for name in names:
        try:
            obj = bus.get_object(name, "/org/mpris/MediaPlayer2")
            props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            status = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
            meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
            title = str(meta.get("xesam:title", "")).strip()
            artists = meta.get("xesam:artist", [])
            artist = ", ".join(str(a) for a in artists) if artists else ""
            album = str(meta.get("xesam:album", "")).strip()
            art = str(meta.get("mpris:artUrl", "")).strip()
            length_us = int(meta.get("mpris:length", 0) or 0)
            try:
                pos_us = int(props.Get("org.mpris.MediaPlayer2.Player", "Position") or 0)
            except Exception:
                pos_us = 0
            try:
                identity = str(props.Get("org.mpris.MediaPlayer2", "Identity"))
            except Exception:
                identity = name.split(".")[-1]

            try:
                shuffle = bool(props.Get("org.mpris.MediaPlayer2.Player", "Shuffle"))
            except Exception:
                shuffle = False
            try:
                ls = str(props.Get("org.mpris.MediaPlayer2.Player", "LoopStatus")).lower()
                repeat = "track" if ls == "track" else ("context" if ls == "playlist" else "off")
            except Exception:
                repeat = "off"

            if not title and status != "playing":
                continue

            score = 0
            if status == "playing":
                score += 100
            elif status == "paused":
                score += 20
            if "spotify" in name.lower():
                score += 10

            candidates.append((score, {
                "bus_name": name,
                "player_name": identity,
                "status": status,
                "title": title,
                "artist": artist,
                "album": album,
                "art_url": art,
                "duration": length_us // 1_000_000 if length_us > 0 else 0,
                "position": pos_us // 1_000_000 if pos_us > 0 else 0,
                "shuffle": shuffle,
                "repeat": repeat,
            }))
        except Exception:
            continue

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)
    best = candidates[0][1]
    _last_player_bus = best["bus_name"]
    if best["art_url"].startswith("file://"):
        _last_art_path = urllib.parse.unquote(best["art_url"][7:])
        best["art_local"] = True
    else:
        best["art_local"] = False
    return best


def _spotify_uri_from_meta(meta):
    tid = str(meta.get("mpris:trackid", ""))
    if tid.startswith("/com/spotify/track/"):
        return "spotify:track:" + tid.split("/")[-1]
    if tid.startswith("spotify:"):
        return tid
    return None


def _find_spotify_bus(bus):
    for name in bus.list_names():
        s = str(name)
        if s.startswith("org.mpris.MediaPlayer2.") and "spotify" in s.lower():
            return s
    return None


def mpris_play_spotify():
    try:
        bus = dbus.SessionBus()
        name = _find_spotify_bus(bus)
        if not name:
            # Launch Spotify desktop silently if not running and wait up to 5s
            try:
                subprocess.Popen(
                    ["/usr/bin/spotify"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                for _ in range(25):
                    time.sleep(0.2)
                    name = _find_spotify_bus(bus)
                    if name:
                        time.sleep(0.6)
                        break
            except Exception:
                return False
        if not name:
            return False

        obj = bus.get_object(name, "/org/mpris/MediaPlayer2")
        props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
        player = dbus.Interface(obj, "org.mpris.MediaPlayer2.Player")
        st = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
        if st == "playing":
            return True

        # 1. Try fast native Play()
        try:
            player.Play()
        except Exception:
            pass
        time.sleep(0.35)
        st = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
        if st == "playing":
            return True

        # 2. If Spotify Connect was stolen/inactive, OpenUri forces immediate local PC playback!
        meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
        uri = _spotify_uri_from_meta(meta)
        if uri:
            try:
                player.OpenUri(uri)
                time.sleep(0.55)
                st = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
                if st == "playing":
                    return True
            except Exception:
                pass

        # 3. Fallback: load Liked Songs collection locally in Spotify PC
        try:
            try:
                props.Set("org.mpris.MediaPlayer2.Player", "Shuffle", dbus.Boolean(True))
            except Exception:
                pass
            player.LoadContextUri("spotify:collection:tracks")
            time.sleep(0.55)
            st = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
            if st != "playing":
                player.Play()
                time.sleep(0.35)
                st = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
            return st == "playing"
        except Exception:
            return False
    except Exception as e:
        print("mpris_play_spotify error:", e, flush=True)
    return False


def mpris_play_uri(uri: str):
    if not uri:
        return False
    try:
        bus = dbus.SessionBus()
        name = _find_spotify_bus(bus)
        if not name:
            try:
                subprocess.Popen(
                    ["/usr/bin/spotify"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                for _ in range(25):
                    time.sleep(0.2)
                    name = _find_spotify_bus(bus)
                    if name:
                        time.sleep(0.6)
                        break
            except Exception:
                return False
        if not name:
            return False
        obj = bus.get_object(name, "/org/mpris/MediaPlayer2")
        player = dbus.Interface(obj, "org.mpris.MediaPlayer2.Player")
        try:
            player.LoadContextUri(uri)
        except Exception:
            player.OpenUri(uri)
        time.sleep(0.45)
        try:
            props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            if str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower() != "playing":
                player.Play()
                time.sleep(0.25)
        except Exception:
            pass
        return True
    except Exception as e:
        print("mpris_play_uri error:", e, flush=True)
        return False


def mpris_action(action: str):
    media = get_mpris_media()
    target = media["bus_name"] if media else _last_player_bus
    if not target:
        return False
    bus = dbus.SessionBus()
    obj = bus.get_object(target, "/org/mpris/MediaPlayer2")
    props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
    player = dbus.Interface(obj, "org.mpris.MediaPlayer2.Player")
    if action == "shuffle":
        try:
            cur = bool(props.Get("org.mpris.MediaPlayer2.Player", "Shuffle"))
            props.Set("org.mpris.MediaPlayer2.Player", "Shuffle", dbus.Boolean(not cur))
            time.sleep(0.08)
            return True
        except Exception:
            return False
    if action == "repeat":
        try:
            cur = str(props.Get("org.mpris.MediaPlayer2.Player", "LoopStatus"))
            nxt = {"None": "Playlist", "Playlist": "Track", "Track": "None"}.get(cur, "Playlist")
            props.Set("org.mpris.MediaPlayer2.Player", "LoopStatus", dbus.String(nxt))
            time.sleep(0.08)
            return True
        except Exception:
            return False
    method_map = {
        "play_pause": "PlayPause",
        "play": "Play",
        "pause": "Pause",
        "next": "Next",
        "previous": "Previous",
    }
    method = method_map.get(action)
    if not method:
        return False
    before = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
    before_meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
    before_title = str(before_meta.get("xesam:title", ""))
    getattr(player, method)()
    if action == "play_pause":
        after = before
        for _ in range(10):
            time.sleep(0.04)
            after = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
            if after != before:
                return True
        if after == before and before != "playing" and "spotify" in target.lower():
            # Wake passive Spotify Connect locally via OpenUri / LoadContextUri instead of failing
            meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
            uri = _spotify_uri_from_meta(meta)
            if uri:
                player.OpenUri(uri)
                time.sleep(0.25)
                return True
            try:
                player.LoadContextUri("spotify:collection:tracks")
                time.sleep(0.25)
                return True
            except Exception:
                pass
        return after != before
    if action in ("next", "previous"):
        for _ in range(14):
            time.sleep(0.035)
            cur_meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
            if str(cur_meta.get("xesam:title", "")) != before_title:
                break
        return True
    return True


def graceful_poweroff():
    def _do():
        time.sleep(0.5)
        # 1. Ask KDE Plasma 6 to gracefully close all apps & shut down
        r = subprocess.run(
            ["qdbus6", "org.kde.Shutdown", "/Shutdown", "logoutAndShutdown"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if r.returncode != 0:
            subprocess.run(["systemctl", "poweroff"], check=False)
    threading.Thread(target=_do, daemon=True).start()


def graceful_suspend():
    def _do():
        time.sleep(0.5)
        subprocess.run(["systemctl", "suspend"], check=False)
    threading.Thread(target=_do, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _authorized(self):
        ip = self.client_address[0]
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        if ip not in ALLOWED_IPS:
            self.send_error(403, "Forbidden IP")
            return False
        tok = self.headers.get("X-Gale-Token", "")
        if tok != AUTH_TOKEN:
            self.send_error(401, "Invalid Token")
            return False
        return True

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authorized():
            return
        if self.path == "/status":
            with _telem_lock:
                telem = dict(_telem_cache)
                audio = dict(_audio_cache)
            self._json(200, {
                "pc_online": True,
                "media": get_mpris_media(),
                "telemetry": telem,
                "audio": audio,
                "ts": int(time.time()),
            })
        elif self.path.startswith("/art"):
            if _last_art_path and os.path.isfile(_last_art_path):
                with open(_last_art_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
        else:
            self.send_error(404)

    def do_POST(self):
        if not self._authorized():
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}

        if self.path == "/rgb":
            if body.get("off"):
                # Return keyboard & mouse to clean white when room lights turn off
                schedule_rgb(255, 255, 255)
                self._json(200, {"ok": True, "hex": "FFFFFF"})
            else:
                r = max(0, min(255, int(body.get("r", 0))))
                g = max(0, min(255, int(body.get("g", 0))))
                b = max(0, min(255, int(body.get("b", 0))))
                rc, gc, bc = calibrate_peripheral_rgb(r, g, b)
                schedule_rgb(rc, gc, bc)
                self._json(200, {"ok": True, "hex": f"{rc:02X}{gc:02X}{bc:02X}"})
        elif self.path == "/media/play_spotify":
            ok = mpris_play_spotify()
            self._json(200, {"ok": ok, "action": "play_spotify", "media": get_mpris_media()})
        elif self.path == "/media/play_uri":
            ok = mpris_play_uri(str(body.get("uri", "")))
            self._json(200, {"ok": ok, "action": "play_uri", "media": get_mpris_media()})
        elif self.path.startswith("/media/"):
            act = self.path.split("/media/", 1)[1]
            ok = mpris_action(act)
            self._json(200, {"ok": ok, "action": act, "media": get_mpris_media()})
        elif self.path == "/audio/mode":
            st = apply_audio_mode(str(body.get("mode", "")))
            self._json(200, {"ok": True, "audio": st})
        elif self.path.startswith("/macro/"):
            mname = self.path.split("/macro/", 1)[1]
            ok = run_pc_macro(mname)
            self._json(200, {"ok": ok, "macro": mname})
        elif self.path == "/poweroff":
            graceful_poweroff()
            self._json(200, {"ok": True, "action": "poweroff"})
        elif self.path == "/suspend":
            graceful_suspend()
            self._json(200, {"ok": True, "action": "suspend"})
        else:
            self.send_error(404)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    threading.Thread(target=_telemetry_loop, daemon=True).start()
    srv = ReusableThreadingHTTPServer((HOST, PORT), Handler)
    print(f"gale-pc-agent listening on {HOST}:{PORT}", flush=True)
    srv.serve_forever()
