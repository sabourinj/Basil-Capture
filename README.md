# Basil Capture

Quick-capture barcode consumption for [Grocy](https://grocy.info/). Scan an item
on a Raspberry Pi with a USB barcode scanner, automatically **consume** it from
Grocy stock, and show the result on a
[SenseCAP Indicator D1](https://www.seeedstudio.com/SenseCAP-Indicator-D1-p-5643.html)
screen — over MQTT, with no physical connection between the Pi and the display.

Basil Capture is a standalone device/service for keeping inventory accurate as
things are consumed or discarded. It works alongside **Basil** (an Android
warehouse-PDA app) but runs entirely on its own — its only dependencies are
Grocy and an MQTT broker.

## How it works

```
[USB barcode scanner]
        | HID keyboard
        v
[Raspberry Pi Zero 2 W] --- reads scan (evdev)
        |                    consumes item (Grocy REST API)
        | publishes status
        v
[MQTT broker (e.g. HA Mosquitto)]
        | status topic (retained)
        v
[SenseCAP Indicator D1] --- subscribes, shows status on 4" LVGL screen
```

The Pi and the Indicator are fully decoupled: the Pi only *publishes* status,
the Indicator only *subscribes*. Neither needs the other's address. If the Pi
goes offline, an MQTT Last-Will flips the Indicator to an "offline" screen.

Status colors: **green** consumed · **red** error · **blue** looking up ·
**grey** idle.

## Repo layout

```
pi/                     Raspberry Pi capture service (Python)
  basil_capture/
    barcode_reader.py   reads the USB HID scanner via evdev
    ssi_scanner.py      Zebra SSI-over-USB-CDC reader + host beeps
    grocy_client.py     Grocy REST client (verified vs Grocy 4.6.0)
    display.py          publishes status to MQTT
    mqtt_tap.py         read-only MQTT listener for the web admin
  main.py               entrypoint / main loop
  config.example.yaml   copy to config.yaml and fill in
  requirements.txt
  setup.sh              installs deps, venv, input-group membership
  basil-capture.service systemd unit
  web_admin.py          optional web GUI: branch switch, update, MQTT view
  basil-capture-web.service  its systemd unit
common/
  basil-display.yaml    shared ESPHome package: the logic both displays run
indicator/
  indicator-d1.yaml     SenseCAP Indicator D1: its hardware and its LVGL layout
  secrets.example.yaml  wifi + mqtt secrets template
reterminal/
  reterminal-d1001.yaml reTerminal D1001: its hardware and its LVGL layout
  secrets.example.yaml  same secrets as the Indicator
tools/
  test_publish.py       fake status publisher to test the screen alone
  test_beep.py          plays SSI beep tones on the scanner
```

## MQTT topics

| Topic | Payload | Notes |
|-------|---------|-------|
| `basil/capture/status` | `{"status","title","body","badge","timeout_ms","undo_id","list_id","repeat_id","print_id","product","ts"}` | retained |
| `basil/capture/availability` | `online` / `offline` | Pi LWT, retained |
| `basil/capture/indicator/availability` | `online` / `offline` | Indicator LWT |
| `basil/capture/reterminal/availability` | `online` / `offline` | reTerminal D1001 LWT |
| `basil/capture/history` | `{"items":[{"id","name"},...]}` | retained; rows of the Recent page |
| `basil/capture/queue_depth` | integer | retained; scans waiting for Grocy |
| `basil/capture/repeat` | repeat token | +1 on a result screen: one more of the same |
| `basil/capture/print_label` | Grocy product id | print this product's label (Inventory results only) |
| `basil/capture/settings/scan_mode` | `consume` / `opened` / `discard` / `inventory` | retained; what the next scan does |
| `basil/capture/ready` | `ready` | Pi, NOT retained: scanner is open. Sent at startup and whenever a display connects; ends the Indicator's Starting Up screen |

`status` is one of `idle`, `scanning`, `success`, `error`, `queued`, `found`.

### Tests

The Pi logic has unit tests — no broker, no Grocy, no screen. From `pi/`:

```
python3 -m unittest discover -s tests
```

They cover the parts with real logic in them: the offline queue's ordering and
crash recovery, the scan-mode wording, the +1 that folds into a running total,
undo across several transactions, and the Recent list.

### Recent

Undo used to last only as long as the result screen. **Settings → Recent** now
lists the last five transactions, newest first, each with its own Undo — so the
"wait, that was wrong" that arrives ten seconds late still has somewhere to go.

The rows come from a retained MQTT message, so a display that boots later still
gets them, and the Pi only accepts an id it published itself: a tap on a row it
has already forgotten does nothing. A row whose undo fails stays in the list to
be tried again.

### Home Assistant

With `mqtt.discovery: true` (the default) the Pi announces four entities over
MQTT discovery, retained and grouped as one device: last item, status, queued
scans, and scan mode. They only read topics the Pi already publishes, so this
adds no traffic beyond the four retained config messages. Set it to `false` if
you'd rather define the entities yourself.

### Scan modes

A segmented bar at the bottom of the idle screen sets what a scan does, and the
Pi reads it fresh for every scan:

| Mode | What a scan does | Screen |
|------|------------------|--------|
| Consume | takes one off the shelf (`spoiled: false`) | plain header |
| Opened | marks stock opened in Grocy, consuming nothing | lavender |
| Discard | consumes it flagged spoiled: thrown out, not used | red |

Consume's chip is deliberately quiet — a tonal lift off the bar in the body
purple — because it is what a scan does anyway. The other two carry the colour
their result screen uses: they change the outcome, so they are meant to be
noticed.

**Inventory** sits apart from those three, in its own pill, because it books
nothing at all: a scan looks the product up and shows what it is and how many
are in stock, and offers two buttons — add to the shopping list, or print its
label. Printing goes through Grocy's own label printer, so Grocy needs
`FEATURE_FLAG_LABELPRINTER` and a `LABEL_PRINTER_WEBHOOK`; without them the
display says *No label printer* rather than failing quietly.

The mode is retained on MQTT, so both displays and the Pi always agree. It is
sticky while you work, but it resets to Consume when the screen times out and
goes dark: Opened and Discard change what a scan does to stock, and the next
person at the shelf shouldn't inherit one from whoever was there before. It is
deliberately *not* kept in the displays' flash either, so a power cycle lands
back on plain Consume.

`queued` means Grocy couldn't be reached, so the scan was written to the
Pi's on-disk queue and will be replayed when Grocy answers again. A scan
Grocy *does* answer and refuse is an `error`, not queued — retrying it
would never change the answer. See `behavior.offline_queue_*` in
`config.example.yaml`.

`badge` is the stock pill under the product name — what's left after a consume
(`"3 remaining"`), or `"Last available"` when that was the last one. The pill
sizes to its content, so both fit the same widget. It is `""` elsewhere, which
hides it — including when the Grocy stock lookup fails, so a count is never
invented.

`timeout_ms` is how long the Pi will leave that screen up, taken straight from
`result_display_sec`. The Indicator drains a countdown bar over exactly that
span, so the duration lives in the Pi's config alone and changing it needs no
reflash. It is `0` on screens that don't time out, which hides the bar.

The result screen is interruptible: scanning during the countdown cuts it short
and processes the new item immediately, rather than queueing behind it.

## Prerequisites

- Raspberry Pi (Zero 2 W or better) with Raspberry Pi OS
- USB barcode scanner in HID-keyboard mode (the default for most), or a
  Zebra/Symbol scanner in SSI over USB CDC mode for error beeps (see step 4)
- A running Grocy instance + an API key (Grocy -> Settings -> Manage API keys)
- An MQTT broker. These instructions assume the Home Assistant **Mosquitto
  broker** add-on, which authenticates against Home Assistant user accounts.
- A SenseCAP Indicator D1

## Setup

### 1. Broker / credentials (Home Assistant Mosquitto add-on)

The Mosquitto add-on delegates auth to Home Assistant users (its `logins:` list
is empty by default). Create a dedicated local HA user for this project:

- Settings -> People -> Users -> Add user
- Name e.g. `basil-capture`, enable **Local access only**, set a strong password.

Use those credentials in **both** the Pi and Indicator configs below. Use the
broker's **LAN IP** (e.g. `192.168.1.x`), not a public hostname — MQTT traffic
should stay on the local network, on port `1883`.

### 2. Raspberry Pi

```bash
git clone https://github.com/<you>/basil-capture.git
cd basil-capture/pi
./setup.sh                 # installs deps, venv, adds you to 'input' group
nano config.yaml           # fill in Grocy key, MQTT host/creds, scanner path
```

Find the scanner's stable device path:

```bash
ls -l /dev/input/by-id/
# use the entry ending in -event-kbd
```

Log out and back in (so `input` group membership applies), then test:

```bash
./venv/bin/python main.py
```

Scan something — you should see it consume in Grocy and update the Indicator.

Install as a service so it runs on boot:

```bash
sudo cp basil-capture.service /etc/systemd/system/
# edit the User= / paths in the unit if you're not using the 'pi' user
sudo systemctl daemon-reload
sudo systemctl enable --now basil-capture
journalctl -u basil-capture -f     # watch logs
```

#### Optional: the web admin

Switching branches on the Pi to try a build means SSH, which is tedious from a
phone. `pi/web_admin.py` is a small page that shows the current branch and
commit and offers branch switch, update, restart, plus the tail of the
service log.

It also watches the scanner over MQTT, so the page can say what the Pi is
actually doing and not only what it is running: the current scan mode, the
screen now showing, the last item, the offline queue, and whether the broker
still believes the Pi is online. **Live MQTT log** is the running tail of
every message on the `basil/capture/` topics, newest first, with retained
ones marked — usually enough to see why a display is showing the wrong thing
without attaching a broker client of your own.

Both update themselves a couple of times a second, without reloading the
page: a few lines of inline JavaScript poll `/state`, which answers out of
memory and asks the page which fragments it actually shows, so the index
isn't handed the whole log to throw away. The git panel and the service log
are not live — they answer questions nobody asks twice a second, and each
one costs a subprocess. With JavaScript off, everything still renders; it
just needs a reload.

It reuses the `mqtt:` section the scanner already uses, under its own client
id (`-web`), and only ever subscribes: it publishes nothing, announces
nothing and sets no Last Will, so it can never be mistaken for the scanner.
The log is in memory, so restarting the web server clears it. Set
`web_admin.mqtt: false` to leave the broker alone entirely; with no `mqtt:`
section the panel just says so. Nothing else here needs anything beyond the
Python standard library.

It asks GitHub what is new every time the page loads — throttled to once
every 30 seconds, so the reloads that follow an action are free — and says
when it last managed it. Reloading is how you check again; being unable to
reach GitHub costs you a line on the page, not the page.

Every action answers with a redirect, so the browser never sits on a POST and
a refresh can't repeat a branch switch or a restart.

Add a `web_admin:` section to `config.yaml` with a long random `token`, then:

```bash
sudo cp basil-capture-web.service /etc/systemd/system/
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now basil-capture-web
```

It listens on port 8088. For the **Restart service** button (which restarts
the scanner) to work, the user running it needs one narrowly scoped sudo
rule — check the path first with
`which systemctl`, then `sudo visudo -f /etc/sudoers.d/basil-capture`:

```
pi ALL=(root) NOPASSWD: /usr/bin/systemctl restart basil-capture
```

Without that rule everything else still works; the button just reports that it
needs a password. It is a separate unit from `basil-capture.service` on
purpose: a crash here can't stop scans, and restarting the scanner from the
page doesn't restart the thing serving the page.

**Restart web server** is how the web admin updates itself, since a pull only
changes the file on disk and the running process keeps the old code. It needs
no sudo rule: the unit is `Restart=on-failure`, so the page answers the
request, waits two seconds and exits non-zero, and systemd starts it again
after `RestartSec`. The browser lands on a page that reloads itself once the
replacement is up. Run by hand rather than under systemd, the button refuses
instead — nothing would bring it back.

**This page changes the code the Pi runs.** It refuses to start without a
token, only accepts branch names git itself just reported, never builds a
shell command from anything you type, and blocks an update when tracked files
have uncommitted changes. It is still one shared password on your LAN — don't
forward the port.

### 3. The displays: one shared package, two device files

Both displays run the same firmware logic out of `common/basil-display.yaml`,
an ESPHome package that each device file pulls in:

```yaml
packages:
  basil_display: !include ../common/basil-display.yaml
```

That package holds everything a display *does* — the MQTT topics and their
handlers, the state, `refresh_screen` and the rest of the screen logic. Each
device file holds what is genuinely its own: the chip and the hardware wired to
it, the `mqtt:` broker credentials (`!secret` is resolved against the folder of
the file being built, so those stay next to that folder's `secrets.yaml`), the
whole `lvgl:` widget tree at that panel's sizes and fonts, and a handful of
substitutions the package asks for — `self_availability_topic`,
`owns_result_sec`, `status_group_dy` and `footer_dy`.

The widget trees stay per-device deliberately: 480x480 against 800x1280, with
different fonts throughout, so sharing them would produce a worse file than the
two there are. What they share instead is the *ids*. The package shows, hides
and writes to widgets by name — `lbl_title`, `btn_undo`, `mode_bar`, `reticle`,
`row_hist_0`..`4` and the rest — so those names have to match in both `lvgl:`
blocks. Rename one in a device file and that device's build fails, which is the
point: the mistake can't reach the other display.

Because the two files are built from their folders in this repo, build them
from a checkout (`esphome run indicator/indicator-d1.yaml`) rather than by
pasting a single file into the ESPHome dashboard — the `!include` above is
relative to the device file. If you do work from a dashboard with no checkout,
swap the include for ESPHome's remote-package form, which fetches the same file
from GitHub (the repo has to stay public, as it already does for the
reTerminal's logo):

```yaml
packages:
  basil_display:
    url: https://github.com/sabourinj/Basil-Capture
    files: [common/basil-display.yaml]
    ref: main
```

### 3a. SenseCAP Indicator D1 (ESPHome)

1. Build `indicator/indicator-d1.yaml` from a checkout of this repo, so the
   `common/` package next to it is found.
2. Merge `indicator/secrets.example.yaml` into your ESPHome `secrets.yaml`
   with real Wi-Fi + MQTT values (same broker/creds as the Pi).
3. **First flash over USB-C** (the port on the *bottom* of the unit). After
   that, updates go over the air.

### 3b. Optional: reTerminal D1001 (8" display)

`reterminal/reterminal-d1001.yaml` is the same status display at 8", for a
station where the Indicator is too small. It speaks the same MQTT protocol, so
it can run next to the Indicator or replace it, and the Pi needs no config
change: it answers both displays' birth messages by default
(`display_availability_topics` in `config.example.yaml`).

1. Use ESPHome 2026.10 or newer (ESP32-P4, the `mipi_dsi` D1001 preset and the
   `gsl3670` touch driver).
2. Build `reterminal/reterminal-d1001.yaml` with the same `secrets.yaml` values
   as the Indicator, again from a checkout so `common/` is found. The logo is
   downloaded from this repo at compile time, so nothing needs copying next to
   it, but the build needs network access and the repo has to stay public.
3. Pick the orientation with the `rotation` substitution: `"0"` is portrait
   (the panel's native orientation), `"90"` or `"270"` is landscape on the
   included stand. The layout adapts to either.
4. First flash over USB-C; afterwards OTA.

Two hardware values come from community configs rather than Seeed's docs and
are marked UNVERIFIED in the YAML: `engineering_sample: true` (try `false` if
the build or boot fails) and the IO-expander pins that power the LCD (check
these if the backlight comes on but the panel stays black). If taps land in the
wrong place after changing `rotation`, add a `transform:` to `touchscreen:`.

With two displays, the result-time slider on either one sets it for both: the
reTerminal follows the retained `settings/result_sec` value. The Indicator
pushes its own stored value when the Pi comes online, so after a Pi restart the
Indicator's setting wins. That is the `owns_result_sec` substitution — exactly
one display sets it to `"true"`.

The D1001's camera is not used: ESPHome has no driver for it yet.

### 4. Optional: error beeps on the scanner (Zebra/Symbol SSI mode)

In its default HID Keyboard mode the scanner only talks *to* the Pi, so the
Pi can't make it beep. Zebra/Symbol scanners (e.g. the DS9308) can be
switched to **SSI over USB CDC**, a two-way serial mode, which lets the Pi
play a distinct tone for each outcome right at the scanner:

| Outcome | Default tone |
|---------|--------------|
| Service started | low→high |
| Consumed | *(silent: the scanner's own decode beep is enough)* |
| Grocy refused it (unknown barcode, out of stock) | 3 short high |
| Grocy unreachable / timed out | fast warble |
| Not a product code (URL QR etc.) | 3 short high |
| Undo succeeded / failed | high→low / 3 short high |
| Added to shopping list / failed | low→high / 3 short high |

1. Scan the **"SSI over USB CDC"** barcode in your scanner's Product
   Reference Guide (USB Interface → USB Device Type). The scanner
   re-enumerates as a serial port.
2. Find it: `ls -l /dev/serial/by-id/` (the Zebra/Symbol entry).
3. In `config.yaml` set `scanner.mode: ssi` and point `device_path` at that
   entry. Tones are tunable under `scanner.beeps`.
4. Try the tones (with the service stopped, since it holds the port):
   ```bash
   ./venv/bin/python ../tools/test_beep.py /dev/serial/by-id/usb-Zebra...
   ```
   Each line should report `ACK`. If none do, the scanner isn't in SSI mode.

Your user needs to be in the `dialout` group (`setup.sh` does this). If
`ModemManager` is installed (it isn't on Raspberry Pi OS Lite), it may probe
the port at boot. Either remove it or blacklist the scanner for it.

To go back, scan the "USB Keyboard (HID)" barcode and set `mode: hid`.

## Testing the screen without a scanner

Verify the display reacts before wiring up the scanner or Grocy:

```bash
pip install paho-mqtt
python tools/test_publish.py --host 192.168.1.x --user basil-capture --password '...'
# cycles idle -> scanning -> success -> error every 2s

# or one shot:
python tools/test_publish.py --host ... --user ... --password ... --once success
```

## Troubleshooting

**Indicator screen is black / no backlight.** Almost always PSRAM config. The
`psram: octal` block and the four `sdkconfig_options` in the YAML are required.
If it's still dark, some board revisions gate the backlight through the PCA9554
I/O expander rather than GPIO45 directly — see the comment near `output:` in the
YAML.

**Scans do nothing / appear in the console.** The service must be able to
`grab()` the input device — confirm you're in the `input` group (`groups`) and
that `device_path` points at the `-event-kbd` entry.

**Grocy returns "Unknown barcode".** The barcode isn't linked to a product yet.
Add it in Grocy (product -> barcodes) first.

**Nothing on the Indicator but Pi logs look fine.** Check both are connected to
the same broker/creds, and that the broker is running. Use an MQTT client (e.g.
MQTT Explorer) to watch `basil/capture/status`.

## Notes

- Grocy REST calls are verified against the **Grocy 4.6.0** OpenAPI spec:
  `POST /stock/products/by-barcode/{barcode}/consume` with body
  `{"amount","transaction_type":"consume","spoiled"}`; a 200 returns a JSON
  array of booking objects.
- The `spoil_on_consume` config option maps to Grocy's `spoiled` flag.

## License

MIT — see [LICENSE](LICENSE).
