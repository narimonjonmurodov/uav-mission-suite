<p align="center">
  <img src="docs/images/banner.svg" alt="UAV Mission Suite" width="100%">
</p>

<p align="center">
  <b>Author:</b> Murodov Narimonjon Muxtorovich
</p>

# UAV Mission Suite

A person‑detection system for a fixed‑wing UAV:

- **Air side (Jetson):** a Jetson on the aircraft finds people in the gimbal camera video. For each detection it saves a 640×640 image with the GPS position from the flight controller, and sends both to the ground over the datalink.
- **Ground side (PC):** the **Unified GCS** app receives and verifies every detection and shows it on an offline map. It also gives you the live gimbal video, the Jetson's service logs, a pre‑flight check and a terminal on the Jetson.

Installers for the ground app are on the **Releases** page, and the release notes explain how to install and use it. This README explains the whole system and how to set up both sides.

---

## Contents

1. [Architecture](#1-architecture)
   - [Screenshots](#screenshots)
2. [Data flow and protocol](#2-data-flow-and-protocol)
3. [Network and ports](#3-network-and-ports)
4. [Repository layout](#4-repository-layout)
5. [Jetson setup](#5-jetson-setup)
6. [Ground PC setup](#6-ground-pc-setup)
7. [Before every flight](#7-before-every-flight)
8. [Troubleshooting](#8-troubleshooting)
9. [Author](#9-author)

**Placeholders used in this README** (replace them with your values):

| Placeholder | Meaning |
|---|---|
| `<gcs-ip>` | static IP of the ground PC |
| `<jetson-ip>` | IP of the Jetson |
| `<camera-ip>` | IP of the gimbal camera |
| `<jetson-user>` | your login name on the Jetson |
| `<mission-folder>` | the folder on the Jetson that holds `run.py` and `air_transmitter.py` |
| `<splitter-folder>` | the folder on the Jetson that holds `mav_splitter.py` |

All devices must be in the same subnet, for example the datalink's default `192.168.144.x` subnet.

---

## 1. Architecture

<p align="center">
  <img src="docs/images/architecture.svg" alt="System architecture: aircraft with flight controller, Jetson and gimbal camera, connected over the datalink to the Unified GCS ground station" width="100%">
</p>

### Air side (Jetson)

| Component | Runs as | Job |
|---|---|---|
| `mav_splitter.py` | systemd service | Owns the flight controller's serial port. It copies every MAVLink byte **unchanged** to UDP `127.0.0.1:14551` (for `run.py`) and `127.0.0.1:14550` (free for one more script), and sends commands back to the FC. It only reads the stream to write clear `[OK]`/`[WARN]`/`[ERROR]` log lines (FC found, GPS fix, wiring or baud problems). |
| `run.py` | systemd service, via `start_mission.sh` | Reads the camera's RTSP stream with hardware decoding (GStreamer), runs the TensorRT person detector, and tracks each person with an ID. For every new person it saves a 640×640 crop (`N.jpg`) with all boxes drawn and the GPS data (`N.txt`). Each file is written atomically. |
| `air_transmitter.py` | systemd service, via `start_transmitter.sh` | Watches `images/`, sends each `N.jpg` + `N.txt` pair to the GCS over TCP, and deletes the pair **only** after the GCS confirms it with a matching SHA‑256. If the link drops, pairs stay on the Jetson and are sent later. |
| `start_mission.sh` | called by the vision service | Waits until the camera answers a ping, runs your camera setup scripts, then starts `run.py`. |
| `start_transmitter.sh` | called by the transmitter service | Starts `air_transmitter.py` in the mission folder. |

### Ground side (PC)

**Unified GCS** is a PyQt5 desktop app for Ubuntu and Windows.

| Page | Uses | Job |
|---|---|---|
| Connection | SSH | Saves the Jetson login (only if it works), the camera IP and the Jetson images folder. Checks that this PC has `<gcs-ip>`. |
| Detections | TCP 5055 | Receives detections (Start / Stop), verifies them and stores them in sessions. Shows image, GPS and flight data, and a datalink log. **Check / Clear** count or delete the detections still waiting on the Jetson. |
| Offline map | internet (optional) | A street map that also works without internet. Areas are saved in advance with **Download this view**. It runs in its own low‑priority process. |
| Gimbal | RTSP 8554, UDP 37260 | Live video plus angle, zoom and focus control. Video runs only while the page is open. |
| Services | SSH | Live `journalctl -f` of any Jetson service, with name suggestions. Read‑only. |
| Pre‑flight Check | SSH, RTSP | One button. Shows **READY FOR FLIGHT** or **NOT READY**, with reasons. |
| Terminal | SSH | A full shell on the Jetson. |

### Screenshots

> The screenshots were taken from the installed app connected to a test Jetson, with example addresses (`192.168.144.x`, user `jetson`) and sample detections.

<table>
  <tr>
    <td width="50%"><img src="docs/images/app-detections.png" alt="Detections page"><br><b>Detections</b>: every person found, with image, GPS and flight data.</td>
    <td width="50%"><img src="docs/images/app-offline-map.png" alt="Offline map"><br><b>Offline map</b>: where the image was taken, plus all other detections.</td>
  </tr>
  <tr>
    <td><img src="docs/images/app-gimbal.png" alt="Gimbal page"><br><b>Gimbal</b>: live camera with angle, zoom and focus control.</td>
    <td><img src="docs/images/app-preflight.png" alt="Pre-flight Check page"><br><b>Pre‑flight Check</b>: one button, clear READY / NOT READY.</td>
  </tr>
  <tr>
    <td><img src="docs/images/app-services.png" alt="Services page"><br><b>Services</b>: live logs of the Jetson services, colour‑coded.</td>
    <td><img src="docs/images/app-services-suggest.png" alt="Service name suggestions"><br><b>Services</b>: type a few letters and pick the service.</td>
  </tr>
  <tr>
    <td><img src="docs/images/app-connection.png" alt="Connection page"><br><b>Connection</b>: Jetson login, camera IP and network check.</td>
    <td><img src="docs/images/app-terminal.png" alt="Terminal page"><br><b>Terminal</b>: a full shell on the Jetson.</td>
  </tr>
</table>

---

## 2. Data flow and protocol

<p align="center">
  <img src="docs/images/data-flow.svg" alt="How one detection travels from run.py to the ground station, and is deleted on the Jetson only after a verified ACK" width="100%">
</p>

1. `run.py` detects a new person and writes `N.jpg` (640×640) and `N.txt`:
   ```
   timestamp: …
   latitude: …
   longitude: …
   altitude_msl_m: …
   altitude_rel_m: …
   heading_deg: …
   confidence: …
   gps_status: …
   ```
   `gps_status` is one of: `NO_GPS`, `NO_FIX`, `2D_LOCK`, `3D_LOCK`, `DGPS`, … , `STALE`, `LINK_LOST`, `NO_HEARTBEAT`.
2. `air_transmitter.py` sends one frame per pair over TCP to `<gcs-ip>:5055`:
   ```
   [4-byte big-endian header length][header JSON][JPG bytes][TXT bytes]
   header = {id, jpg_name, jpg_size, jpg_sha256, txt_name, txt_size, txt_sha256}
   ```
3. The GCS checks both SHA‑256 values, saves the files, and answers `ACK:<id>:OK`.
4. Only after this ACK does the Jetson delete its copy. Any other answer, or no answer, means the pair stays and is sent again.

Because of this, no detection is lost when the link drops, the GCS is stopped, or the GCS restarts. A pair that is sent twice (for example after a lost ACK) is recognised and only acknowledged again.

---

## 3. Network and ports

| From → To | Port | What |
|---|---|---|
| Jetson → GCS | TCP 5055 | detections (images + GPS) |
| GCS → Jetson | TCP 22 | SSH: services, pre‑flight, terminal, Check / Clear |
| GCS / Jetson → camera | TCP/UDP 8554 | RTSP video `rtsp://<camera-ip>:8554/main.264` |
| GCS → camera | UDP 37260 | gimbal angle / zoom / focus commands |
| inside the Jetson | UDP 14551 | MAVLink, splitter → `run.py` |
| inside the Jetson | UDP 14550 | MAVLink, splitter → optional second script |

The ground PC's Ethernet port must have the static IP `<gcs-ip>`, mask `255.255.255.0`, and it must match `GCS_IP` in `air_transmitter.py`.

---

## 4. Repository layout

```
ground/
├── gcs_suite/               Unified GCS app (Python source)
│   ├── main.py, run_gcs.sh, run_gcs.bat, requirements.txt
│   ├── assets/
│   └── gcs_app/             pages, receiver, SSH, terminal, offline map, settings
└── packaging/               scripts that build the .deb and the Windows installer
    ├── linux/build_deb.sh
    └── windows/build_exe.sh

jetson/
├── mission/                 copy into <mission-folder>
│   ├── run.py
│   ├── air_transmitter.py
│   ├── start_mission.sh
│   └── start_transmitter.sh
├── forwarders/
│   └── mav_splitter.py      copy into <splitter-folder>
└── systemd/
    └── unbuffered-logs.conf drop-in so service logs appear immediately

docs/
└── images/                  pictures used in this README
```

These files are **not** in this repository. You add them on the Jetson yourself:

- `sulton/best.engine`: the TensorRT model, in `<mission-folder>/sulton/`
- `zr10_pitch.py` and `zr10_setup.py`: camera setup scripts, called by `start_mission.sh`

---

## 5. Jetson setup

<p align="center">
  <img src="docs/images/jetson-setup.svg" alt="Jetson setup in six steps" width="100%">
</p>

Tested target: a Jetson AGX Orin with JetPack installed with NVIDIA SDK Manager.

### 5.1 System and Python packages

1. Install JetPack with **NVIDIA SDK Manager**. This includes CUDA, TensorRT and an OpenCV build with GStreamer.
2. Check that OpenCV has GStreamer:
   ```bash
   python3 -c "import cv2; print(cv2.__version__); print([l for l in cv2.getBuildInformation().splitlines() if 'GStreamer' in l])"
   ```
   It must show `GStreamer: YES`. Do **not** install `opencv-python` from pip: that build has no GStreamer, and `run.py` needs it for the hardware‑decoded RTSP stream.
3. Check TensorRT and CUDA:
   ```bash
   python3 -c "import tensorrt; print(tensorrt.__version__)"
   ```
   ```bash
   ls /usr/local/cuda/lib64/libcudart.so
   ```
4. Install the Python packages:
   ```bash
   sudo apt install python3-pip
   ```
   ```bash
   pip3 install "numpy<2" pymavlink pyserial
   ```
5. Allow your user to open the serial port, and free the port from the serial console:
   ```bash
   sudo usermod -aG dialout <jetson-user>
   ```
   ```bash
   sudo systemctl disable --now nvgetty
   ```
6. Reboot.

### 5.2 Copy the files

1. Copy `jetson/mission/*` into `<mission-folder>`, and `jetson/forwarders/mav_splitter.py` into `<splitter-folder>`.
2. Put your model at `<mission-folder>/sulton/best.engine`. A TensorRT engine only runs on the TensorRT version it was built with, so build it on this Jetson.
3. Put your camera setup scripts `zr10_pitch.py` and `zr10_setup.py` in `<mission-folder>`.
4. Make the scripts executable:
   ```bash
   chmod +x <mission-folder>/*.sh
   ```

### 5.3 Settings to change

All settings are at the top of each file.

| File | Setting | Set to |
|---|---|---|
| `start_mission.sh` | `CAMERA_IP` | `<camera-ip>` |
| `start_mission.sh` | `SCRIPT_DIR` | `<mission-folder>` (full path) |
| `start_transmitter.sh` | `SCRIPT_DIR` | `<mission-folder>` (full path) |
| `air_transmitter.py` | `GCS_IP` | `<gcs-ip>` |
| `run.py` | `RTSP_URL` | `rtsp://<camera-ip>:8554/main.264` |
| `mav_splitter.py` | `SERIAL_PORT`, `BAUD_RATE` | your FC UART, e.g. `/dev/ttyTHS1`, `115200` (must match the FC's `SERIALx_BAUD`) |

Optional `run.py` settings:

| Setting | Default | Meaning |
|---|---|---|
| `CONF_THRESHOLD` | `0.70` | minimum confidence for a detection |
| `TRACK_LOST_TIMEOUT_S` | `5` s | how long a hidden person keeps the same ID |
| `CROP_SIZE` | `640` | size of the saved image |
| `BOX_COLOR`, `DRAW_ID_LABELS` | | how boxes and IDs are drawn |

On the flight controller, set the UART connected to the Jetson to MAVLink (`SERIALx_PROTOCOL` = MAVLink 1 or 2) with the same baud rate.

### 5.4 systemd services

Create one service for each program so that everything starts on boot. The service names below are examples. Use your own names, and replace `<…>`.

`/etc/systemd/system/mav-splitter.service`
```ini
[Unit]
Description=MAVLink serial splitter
After=network.target

[Service]
User=<jetson-user>
WorkingDirectory=<splitter-folder>
ExecStart=/usr/bin/python3 <splitter-folder>/mav_splitter.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/uav-vision.service`
```ini
[Unit]
Description=Person detection (run.py)
After=network-online.target mav-splitter.service
Wants=network-online.target

[Service]
User=<jetson-user>
ExecStart=<mission-folder>/start_mission.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/uav-transmitter.service`
```ini
[Unit]
Description=Detection transmitter to GCS
After=network-online.target
Wants=network-online.target

[Service]
User=<jetson-user>
ExecStart=<mission-folder>/start_transmitter.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Enable and start them:
```bash
sudo systemctl daemon-reload
```
```bash
sudo systemctl enable --now mav-splitter uav-vision uav-transmitter
```

If you already have services, add the unbuffered‑log setting to each Python service once (it is also in `jetson/systemd/unbuffered-logs.conf`):
```bash
sudo systemctl edit <service-name>
```
Paste these lines, save, then restart the service:
```ini
[Service]
Environment=PYTHONUNBUFFERED=1
```

### 5.5 Check the Jetson side

```bash
journalctl -u mav-splitter -f
```
You should see `[OK] Flight controller FOUND …`, then a `[STATUS] FC: OK …` line every 10 s.

```bash
journalctl -u uav-vision -f
```
You should see `[MAVLink] Flight controller found …`, then every 2 s a line like:
`[Flight Status] FPS: 18.0 | … | GPS: 3D_LOCK | Sats: 14 | HDOP: 0.80 | Pos: …`

```bash
journalctl -u uav-transmitter -f
```
You should see `[Transmitter] Connected to GCS at <gcs-ip>:5055`, then a `VERIFIED & DELETED #N …` line for each pair the GCS confirmed. `Link interrupted … Retrying every 2 s` means the GCS can't be reached, or is stopped.

You can also watch all of this from the ground on the app's **Services** page.

---

## 6. Ground PC setup

### 6.1 With the installer (recommended)

Download the installer for your system from **Releases**:

- **Ubuntu 22.04+:**
  ```bash
  sudo apt install ./unified-gcs_<version>_amd64.deb
  ```
- **Windows 10/11:** run `Unified-GCS-Setup-<version>.exe`. The installer also opens TCP 5055 in Windows Firewall for the app.

No Python is needed. The release notes explain each page.

### 6.2 From source

You need Python 3.9 or newer.

**Ubuntu:**
```bash
cd ground/gcs_suite && python3 -m pip install --user -r requirements.txt
```
```bash
./run_gcs.sh
```

**Windows:** run `py -m pip install -r requirements.txt` in `ground\gcs_suite`, then double‑click `run_gcs.bat`. The first time, allow the app in Windows Firewall (private network).

### 6.3 Network

Give the Ethernet port connected to the datalink's ground unit the static IP `<gcs-ip>`, mask `255.255.255.0`. On Ubuntu with `ufw` on, also run:
```bash
sudo ufw allow 5055/tcp
```

### 6.4 First start

1. **Connection** page:
   - enter `<jetson-ip>`, port 22, `<jetson-user>` and the password, then press **Test & Save**
   - enter `<camera-ip>`
   - enter the Jetson images folder `<mission-folder>/images`, then press **Check & Save**
2. **Services** page: add your services, for example `mav-splitter`, `uav-vision` and `uav-transmitter`. Type the first letters to get suggestions.
3. **Detections** page: press **▶ Start**.

### 6.5 Building the installers

Both builds run on Linux. The tools they need are listed at the top of each script.

```bash
ground/packaging/linux/build_deb.sh <work-folder>
```
```bash
ground/packaging/windows/build_exe.sh <work-folder>
```

---

## 7. Before every flight

<p align="center">
  <img src="docs/images/flight-checklist.svg" alt="Before every flight: five steps" width="100%">
</p>

1. Power on the aircraft and the datalink, and connect the ground PC.
2. Open Unified GCS. On **Detections**, press **⟳ Check**. If old or test captures are waiting, press **Clear…**.
3. Press **▶ Start**.
4. On **Pre‑flight Check**, choose the vision service and press **Run pre‑flight check**. Fly only when it shows **READY FOR FLIGHT**.
5. If the area has no internet in the field, open the **Offline map** over the area beforehand (with internet) and press **⬇ Download this view**.

---

## 8. Troubleshooting

| Symptom | Likely cause and where to look |
|---|---|
| No images on the GCS | **▶ Start** not pressed. The PC doesn't have `<gcs-ip>`, or `GCS_IP` in `air_transmitter.py` is different. Port 5055 is blocked by the firewall. The transmitter service is not running (see the **Services** page). |
| Images arrive with `gps_status: NO_HEARTBEAT` | `run.py` gets no MAVLink. Look at the splitter log: no bytes means power or TX/RX wiring; "not valid MAVLink" means wrong baud or `SERIALx_PROTOCOL`; "no permission" means the user is not in `dialout`; "busy" means another program uses the port (e.g. `nvgetty`). |
| `gps_status: NO_FIX` or `STALE` | The FC has no GPS fix yet. Wait for 3D lock, or check the GPS antenna. |
| Vision log shows no FPS | The camera is not reachable, `RTSP_URL` is wrong, or OpenCV has no GStreamer (was a pip OpenCV installed?). |
| `run.py` fails while loading the engine | The engine was built for another TensorRT version. Build it again on this Jetson. |
| A service shows nothing in `journalctl` | Add `PYTHONUNBUFFERED=1` (section 5.4). |
| No video on the Gimbal page | Check `<camera-ip>` on the Connection page, and that the PC can ping it. |
| "Port 5055 is in use" on the GCS | Another program, or a second copy of the GCS, uses the port. Close it. |

---

## 9. Author

**Murodov Narimonjon Muxtorovich**: design and development of UAV Mission Suite (Jetson air side and the Unified GCS ground station).
