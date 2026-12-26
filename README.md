# GeoStation

Portable, Raspberry Pi-based GIS acquisition prototype built for EEL3003 (Elements of Electrical Engineering). GeoStation combines environmental sampling, GNSS, and a motorized single-camera survey head to collect data for later GIS and photogrammetry workflows.

**[Project page](https://red30000.github.io/GeoStation/)** · [Station source](geostation_v4.py) · [Desktop processor](geostation_process_v4.py)

## What it does

- Pan/tilt image capture in a serpentine 3 × 3 view grid at each manually relocated station.
- BME680 temperature, relative humidity, pressure and raw gas resistance; GNSS fix and position via NMEA.
- Local browser dashboard, SQLite log, CSV/GeoJSON export and downloadable survey ZIPs.
- Desktop visual panorama stitching and optional OpenDroneMap reconstruction; an HTML viewer for existing terrain results.

## Hardware

| Component | Role |
|---|---|
| Raspberry Pi 3B+ | acquisition computer / web server |
| IMX290 CSI camera | image capture |
| BME680 (0x77, I²C bus 1) | environmental measurements |
| GNSS module | serial NMEA on /dev/serial0 at 9600 baud |
| PCA9685 (0x40, I²C bus 3; BCM GPIO 5 SDA, GPIO 6 SCL) | PWM controller |
| Two servos | pan and tilt |
| Separate regulated servo supply and common ground | power delivery |
| 3D-printed mount and enclosure | mechanical assembly |

## Setup and run

On Raspberry Pi OS, enable I²C and UART (disable the serial login shell), power down before wiring, and verify camera recognition with `rpicam-hello --list-cameras`. Ensure the PCA9685 separate servo rail is appropriately powered; never drive motors directly from GPIO. The software bus can be enabled with `sudo dtoverlay i2c-gpio bus=3 i2c_gpio_sda=5 i2c_gpio_scl=6` if not already configured. Check `i2cdetect -y 1` and `i2cdetect -y 3`.

```sh
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install -r requirements-pi.txt
python geostation_v4.py
```

Access the loopback-only dashboard via SSH forwarding from your computer:
```sh
ssh -L 8080:127.0.0.1:8080 USER@PI_HOST
```
Open http://127.0.0.1:8080. Keep the dashboard off the public internet; it has no authentication.

**Calibration:** pan ticks 287/307/328; tilt ticks 110/130/150. These are PWM ticks, not degrees, and apply only to the prototype mount. Check physical clearance and power before enabling motion. Old survey plans with different ticks are rejected; start a new survey.

## Desktop processing

In a separate Python environment:
```sh
python -m pip install -r requirements-desktop.txt
python geostation_process_v4.py --mode panorama --zip survey.zip
```

For overlapping views from multiple translated stations, install and start Docker and run:
```sh
python geostation_process_v4.py --mode orthomosaic --zip survey.zip --local
```

Omit `--local` only when adequate distinct GNSS positions are present. Absolute accuracy requires calibrated imagery and surveyed control. Fixed-position rotation can make a panorama but cannot by itself recover reliable depth.

## Prototype results

The second indoor trial captured 36 environmental records; 35 photographs were registered during exploratory processing, producing 30,771 sparse points across three disconnected reconstruction groups and four visual panoramas. These are experimental outputs, not a validated metric surface or geographically accurate orthomosaic. Raw survey photographs, exact location data and private business software are deliberately excluded.

## Repository scope

This is the educational V4 prototype, with its final tilt safety limits restored from the class testing screenshots. It has not been hardware-retested after cleanup. No open-source license has been selected.

Future work: stable power, better overlap and translated viewpoints, lens calibration, surveyed ground control and a more robust enclosure.
