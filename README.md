# Gale Desk Panel — 90 Hz Touch Kiosk & Stream Deck for Home Assistant + Linux Homelabs

[![Python 3](https://img.shields.io/badge/Backend-Zero--Dep_Python_3-3776AB?logo=python&logoColor=white)](#architecture)
[![Home Assistant](https://img.shields.io/badge/Home_Assistant-REST_%2B_WebSocket-41BDF5?logo=homeassistant&logoColor=white)](#quick-start)
[![Wayland Kiosk](https://img.shields.io/badge/UI-90_Hz_Touch_Kiosk-00C853)](#features)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Turn any old Linux smartphone, Raspberry Pi touchscreen, or mini tablet into a **buttery-smooth 90 Hz landscape desk control deck** for **Home Assistant**, your **homelab server**, and your **Linux desktop PC**.

Zero npm build step, zero external Python dependencies for the panel backend, single-file responsive touch UI (`1600×720` landscape native, scales to any widescreen display).

> **Running this on a Xiaomi Redmi 13C / Poco C65 with Mainline Linux 7.4?** See our companion kernel & porting kit: **[`redmi-13c-mainline-linux`](https://github.com/jowyiwnl/redmi-13c-mainline-linux)**.

---

## Features

- **Ambient LED-Synced UI:** The entire interface color palette dynamically adapts to your room's RGB lights (minimal monochrome when lights are off, live accent color when on).
- **Home Assistant Control:** Room lights on/off, interactive color wheel, automatic favorite color presets pulled from Home Assistant via WebSocket, TV power (with multi-MAC Wake-on-LAN), and server volume control.
- **OpenRGB Peripheral Sync:** Automatically synchronizes your Linux PC's keyboard & mouse RGB (via OpenRGB SDK v3 with gamma calibration so keycaps match wall LEDs) whenever you change room lighting, and restores clean white when lights turn off.
- **5 Swipeable Touch Widgets:**
  1. **Always-On Clock & Weather** (stays visible when your PC is awake, wakes to full deck on tap, auto-dims with smooth cubic backlight ramp).
  2. **Homelab Server Telemetry** (CPU temp, CPU %, RAM %, Disk %, live Network RX/TX).
  3. **Live Services Monitor** (real-time Docker & systemd status dots).
  4. **Multi-Device Now Playing** (PC MPRIS + Spotify Connect / Home Assistant `media_player.*` with cover art, play/pause, skip, favorite, and sticky pause).
  5. **PC Stream Deck** (live PC CPU/RAM/GPU/VRAM telemetry, PipeWire audio output switcher Headset / Speakers / Both + Mic mute, one-tap macros: Screenshot, Lock, Terminal, Spotify, Suspend, Graceful Shutdown).
- **Uptime Kuma Visual Alert Banner:** Built-in `/api/alert` webhook endpoint that wakes the screen and flashes a full-width alert banner whenever a homelab service goes down.

---

## Architecture

```mermaid
flowchart LR
    Panel["Touch Kiosk Device\n(Wayland cage + Chromium)"] <-->|HTTP / JSON| Backend["panel/server.py\n(:8080)"]
    Backend <-->|REST + WebSocket| HA["Home Assistant\n(:8123)"]
    Backend <-->|HTTP + Token| PC["pc-agent/gale-pc-agent.py\n(:8769 on Linux PC)"]
    PC <--> OpenRGB["OpenRGB SDK\n(:6742)"]
    PC <--> DBus["MPRIS / PipeWire\n+ nvidia-smi"]
    Kuma["Uptime Kuma"] -->|POST /api/alert| Backend
```

---

## Quick Start

### 1. Configure & run the Desk Panel (on your kiosk device / Pi / Linux phone)

```bash
git clone https://github.com/jowyiwnl/gale-desk-panel.git
cd gale-desk-panel

# Copy and edit the environment config with your Home Assistant URL, token, and entity IDs
sudo cp .env.example /etc/gale-panel.env
sudo nano /etc/gale-panel.env

# Run directly to test (opens on http://<device-ip>:8080)
python3 panel/server.py
```

For production 24/7 operation, copy `panel/` to `/opt/gale-panel/` and enable `systemd/gale-panel.service`:
```bash
sudo mkdir -p /opt/gale-panel
sudo cp -r panel/* /opt/gale-panel/
sudo cp systemd/gale-panel.service /etc/systemd/system/
sudo systemctl enable --now gale-panel.service
```

Launch Chromium in fullscreen Wayland kiosk mode (`cage`):
```bash
cage -- chromium --kiosk --app=http://127.0.0.1:8080 --noerrdialogs --disable-infobars --disable-pinch
```

### 2. Optional: Install the Linux PC Agent (for OpenRGB, MPRIS, GPU Telemetry & PC Deck)

On your Linux desktop PC (`python3-dbus`, `pactl`, and optionally `openrgb --server`):

```bash
# Create a shared secret token (must match PC_AGENT_TOKEN in /etc/gale-panel.env)
openssl rand -hex 24 > ~/.config/gale-pc-agent.token
chmod 600 ~/.config/gale-pc-agent.token

# Install script & user systemd service
install -Dm755 pc-agent/gale-pc-agent.py ~/.local/bin/gale-pc-agent.py
install -Dm644 systemd/gale-pc-agent.service ~/.config/systemd/user/gale-pc-agent.service

# Edit GALE_ALLOWED_IPS and your PipeWire sink/source names (find with: pactl list short sinks)
nano ~/.config/systemd/user/gale-pc-agent.service

systemctl --user daemon-reload
systemctl --user enable --now gale-pc-agent.service
```

### 3. Optional: Uptime Kuma Visual Alerts

In Uptime Kuma, add a **Webhook** notification pointing to:
- **URL:** `http://<panel-ip>:8080/api/alert`
- **Method:** `POST` (JSON)
- Make sure Uptime Kuma's IP is listed in `ALERT_ALLOWED_IPS` inside `/etc/gale-panel.env`.

---

## Configuration Reference

See [`.env.example`](.env.example) for every available variable:
- `HA_URL`, `HA_TOKEN`: Home Assistant endpoint and Long-Lived Access Token.
- `HA_LIGHT_MAIN`, `HA_LIGHT_STRIP`, `HA_TV_ENTITY`, `HA_WEATHER_ENTITY`, `HA_CPU_TEMP_SENSOR`, `HA_SERVER_MEDIA_PLAYER`, `HA_PRIORITY_MEDIA_PLAYERS`: Your Home Assistant entity IDs.
- `PC_IP`, `PC_MAC`, `PC_AGENT_URLS`, `PC_AGENT_TOKEN`: Desktop PC Wake-on-LAN & PC Agent connection.
- `GALE_BACKLIGHT_DIR` (optional env var): Sysfs backlight path for smooth hardware screen dimming.

---

## Credits

Designed and hardware-tested by [@jowyiwnl](https://github.com/jowyiwnl), co-developed with **Antigravity (Google DeepMind)**.

## License

MIT — see [LICENSE](LICENSE).
