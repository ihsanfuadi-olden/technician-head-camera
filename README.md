# Technician Head Camera

Head-worn camera for lab technicians. A Raspberry Pi Zero 2 W with a Camera
Module 3 records 10 s video segments, uploads them over a local Wi-Fi hotspot to
a local server, and is monitored and controlled from a web console.

```
 Pi (firmware/)                    Local server (server/, console/)
 ─────────────────                 ──────────────────────────────────────────
 record.sh     10 s MP4 segments   hotspot      hostapd + dhcpd + NAT
 upload.sh     ──── Wi-Fi ───────▶ concat       joins segments per device
 health_agent  button, vibration,  cleanup      frees disk space
               battery, LED        head-alert   spoken alerts (offline, battery)
 fleet_agent   HTTP API :8080 ◀─── console      web UI :8770
```

## Repository layout

| Folder | Contents |
|---|---|
| [`firmware/`](firmware/README.md) | Pi side: recorder, uploader, health and fleet agents, systemd units, device profiles, deploy script |
| [`server/`](server/README.md) | Local server: segment concat, disk cleanup, head-alert, Wi-Fi hotspot, systemd units |
| [`console/`](console/README.md) | Web console: FastAPI backend and React frontend, optional kiosk window |

## Quick start

1. **Server.** Set up the hotspot and the services, see [`server/README.md`](server/README.md).
2. **Pi.** Install the firmware with `firmware/deploy.sh` and a profile from
   `firmware/profiles/`, see [`firmware/README.md`](firmware/README.md).
3. **Console.** Build the frontend and start the backend, see [`console/README.md`](console/README.md).

## Configuration

Secrets are not stored in this repository. Copy the examples and fill them in:

- `server/hotspot/hotspot.env.example` → `hotspot.env` (hotspot interface, SSID, password)
- `console/.env.example` → environment of the console service
- `firmware/profiles/*.env` → device settings applied by `firmware/apply_profile.sh`

The hotspot SSID and password on the server must match the Wi-Fi settings on the Pi.

## Tests

```bash
cd firmware && python3 -m unittest discover -s tests -p "test_*.py" && bash tests/test_clock_names.sh
cd server/concat && python3 -m unittest discover -s tests
cd console/frontend && npm ci && npm run build
```
