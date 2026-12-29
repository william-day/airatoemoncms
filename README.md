# airatoemoncms

Reads performance data from an Aira heatpump over Bluetooth and sends it to one or more [Emoncms](https://emoncms.org/) servers. It uses the [pyairahome](https://github.com/Invy55/pyairahome) library and runs in Docker.

- Reads the heatpump every 10 seconds, without using the Aira cloud.
- Sends each server its own choice of values, for example everything to a local Emoncms and a short list to emoncms.org.
- Reconnects by itself when Bluetooth drops out.
- Keeps readings while a server is unreachable and sends them later with their original time.

**Contents:** [Requirements](#requirements) · [Installation](#installation) · [Configuration](#configuration) · [Updating](#updating) · [Going back](#going-back) · [Retrying failed uploads](#retrying-failed-uploads) · [Heatpump settings](#heatpump-settings) · [Logs](#logs) · [Troubleshooting](#troubleshooting) · [Upgrading from older versions](#upgrading-from-older-versions) · [Development](#development) · [Disclaimer](#disclaimer)

## Requirements

- A computer with Bluetooth, within range of the heatpump
- Docker and Docker Compose
- An Emoncms server, either your own (free) or [emoncms.org](https://emoncms.org/) (paid)

This has **only** been tested on a Raspberry Pi 4 Model B with Ubuntu 24.04.

The commands below use `docker-compose`, the version packaged with Ubuntu 24.04. With a newer version, use `docker compose` instead.

## Installation

### 1. Install Bluetooth

Ubuntu Server 24.04 does not include it by default.

```bash
sudo apt install bluez
sudo systemctl enable --now bluetooth
```

### 2. Create the configuration

```bash
git clone https://github.com/william-day/airatoemoncms.git
cd airatoemoncms
cp config/airatoemoncms.yml.example config/airatoemoncms.yml
```

Edit `config/airatoemoncms.yml` and set:

- `dhw_target_temp`: the hot water target temperature set in the Aira app, used until the heatpump reports it
- `api_key`: the Read & Write API key of your Emoncms account
- `url`: for your own server, `http://<address>/input/post`

Leave `aira_uuid` as `SCAN` if you do not know it yet.

### 3. Find the heatpump

Skip this step if you already know the UUID. Otherwise start the app with `aira_uuid: SCAN`:

```bash
sudo docker-compose up --build -d
tail -f logs/airatoemoncms.log
```

The log lists what was found, with the UUID first:

```
Found: [{'123e4567-e89b-12d3-a456-426614174000': ('AH-123', '12:34:56:78:9A:BC')}]
```

Some results may be other devices, as Aira uses a Bluetooth company ID that is meant for testing. The app scans again and again until it is stopped. Press Ctrl+C to leave the log, then stop it and put the UUID in the configuration:

```bash
sudo docker-compose down
```

### 4. Start

```bash
sudo docker-compose up --build -d
```

It starts again by itself after a crash or a reboot.

### 5. Check that it works

`logs/airatoemoncms.log` should show `Connected`, with no errors after it. Successful uploads are not logged.

The values then appear on the **Inputs** page of Emoncms, under `AiraHeatPump`. Emoncms only keeps history for inputs that are logged to a feed, so set up feeds for the ones you need.

## Configuration

All settings are in `config/airatoemoncms.yml`. They are checked at startup, and a mistake is explained in the log. After a change, restart the app:

```bash
sudo docker-compose restart
```

### `settings`

| Setting | Meaning |
| --- | --- |
| `aira_uuid` | UUID of the heatpump, or `SCAN` to look for it |
| `dhw_target_temp` | Hot water target temperature, used until the heatpump reports its own. That is read every 5 minutes, so a change in the Aira app is picked up by itself. |
| `scan_interval` | Seconds between readings |
| `retries_before_restart` | How many times to retry a lost connection or a failed reading before the app exits and Docker restarts it. The wait between connection attempts grows from 5 to 80 seconds. |
| `retry_failed_uploads` | `true` keeps readings that could not be uploaded. See [Retrying failed uploads](#retrying-failed-uploads). On in the example configuration, but off if left out. |

### `destination`

A list with one entry per Emoncms server.

| Setting | Meaning |
| --- | --- |
| `url` | Address of the server, ending in `/input/post` |
| `api_key` | Read & Write API key |
| `group` | Name of the node that the inputs appear under |
| `export_rule` | Which values to send, by name from `export_rules` |
| `timeout` | Seconds to wait for the server. 5 if left out. |

Example with two servers:

```yaml
destination:
  - url: https://emoncms.org/input/post
    api_key: <CHANGEME>
    group: AiraHeatPump
    export_rule: minimal
    timeout: 3
  - url: http://192.168.1.50/input/post
    api_key: <CHANGEME>
    group: AiraHeatPump
    export_rule: verbose
```

Each server is handled separately, so a slow or unreachable one delays neither the readings nor the other servers.

### `export_rules`

The example configuration includes these:

| Rule | Values sent |
| --- | --- |
| `minimal` | Power, heat, flow rate, main temperatures, and whether it is heating rooms or hot water |
| `minimal_plus_buffer` | `minimal` and the buffer temperature |
| `minimal_plus_and_energy_balance` | `minimal` and the energy balance |
| `minimal_plus_buffer_and_energy_balance` | `minimal` and both of the above |
| `verbose` | All of the above and detailed values from inside the heatpump. `heatpump_elec` includes the immersion heater here, but not in the other rules. |

To make your own, add a rule with one `input name: path` line per value. Paths starting with `system_check_state/` are values reported by the heatpump. To see them all, set the log level to `DEBUG` (see [Logs](#logs)). Paths starting with `calculated_values/` are worked out by the app:

| Value | Meaning |
| --- | --- |
| `heating_power` | Heat output in watts, from the flow rate and the difference between flow and return temperature. Zero while the immersion heater is on, and from about 10 readings after the heatpump stops. |
| `immersion_elec` | Electrical power in watts while the immersion heater is on, otherwise 0. All power is counted as immersion during that time. |
| `non_immersion_elec` | Electrical power in watts while the immersion heater is off, otherwise 0 |
| `heatpump_dhw` | 1 while heating hot water, otherwise 0 |
| `heatpump_ch` | 1 while running but not heating hot water, otherwise 0 |
| `dhw_target_temperature` | Hot water target reported by the heatpump, or `dhw_target_temp` from the settings if it has not reported one |

Only numbers and on/off values can be sent. Anything else is skipped with a warning in the log.

## Updating

First save the version that is running now, so that you can [go back](#going-back) to it:

```bash
sudo docker tag "$(sudo docker inspect --format '{{.Image}}' airatoemoncms)" airatoemoncms:rollback
cp config/airatoemoncms.yml ~/airatoemoncms-config-backup.yml
```

Then update. Building first keeps the gap in the data short.

```bash
git pull
sudo docker-compose build
sudo docker-compose down
sudo docker-compose up -d
```

Check [Upgrading from older versions](#upgrading-from-older-versions) if you have not updated for a while.

After changing `docker-compose.yml`, only the last two commands are needed.

## Going back

To run the version saved before the last update:

```bash
sudo docker-compose down
sudo docker-compose -f docker-compose.rollback.yml up -d
```

It uses the current configuration, so put back your copy of that too if you changed it for the update.

To return to the latest version:

```bash
sudo docker-compose -f docker-compose.rollback.yml down
sudo docker-compose up -d
```

## Retrying failed uploads

With `retry_failed_uploads: true`, readings that could not be uploaded are stored in `data/` and sent once the server is reachable again. They keep their original time, so the gap in the graphs is filled.

- Readings are kept for up to 31 days, including across restarts.
- Nothing more is stored when the disk has less than 500 MB free.
- Stored readings are sent oldest first, up to 10 per scan. An hour without connection takes about 7 minutes to catch up, a month more than 3 days.
- New readings for that server wait their turn, so its live values lag behind until it has caught up.
- A reading is dropped if Emoncms clearly refuses it. This is logged.

This is on in the example configuration. If your configuration is older, add the setting under `settings`. Without it, readings that fail to upload are lost.

## Heatpump settings

`data/heatpump.json` holds the latest settings read from the heatpump, updated every 5 minutes:

- `state`: heat curves, target temperatures, schedules, software versions and more
- `configuration`: installer settings, such as pump speeds, alarm limits and the immersion heater

`read_at` is when each part was last read. If a part cannot be read, its previous values stay.

The file contains device IDs and serial numbers, so check it before sharing.

## Logs

| File in `logs/` | Contents |
| --- | --- |
| `airatoemoncms.log` | The current month |
| `airatoemoncms-YYYY-MM.log` | Earlier months |
| `airatoemoncms-YYYY-MM.log.gz` | Months more than three months ago, compressed. Read them with `zless`. They are never deleted. |

API keys are replaced by `***`. Logs written by versions before 2026.12.28 may still contain them, so check before sharing those.

The heatpump's software versions are logged after each start, and `Heatpump software changed: ...` when one of them changes.

For more detail, set `AIRATOEMONCMS_LOGLEVEL=DEBUG` in `docker-compose.yml`, then run `sudo docker-compose down` and `sudo docker-compose up -d`. This logs every reading in full, so the file grows quickly.

## Troubleshooting

| In the log | What to do |
| --- | --- |
| `Configuration problem: ...` | Correct what it describes in `config/airatoemoncms.yml`. The app keeps restarting until then. |
| `Failed to connect to the heatpump` | Check that Bluetooth is running (`systemctl status bluetooth`) and that the heatpump is in range. If the Aira app is connected over Bluetooth, closing it may help. If it never connects, check the UUID with `SCAN`. |
| `Bluetooth connection lost - reconnecting` | Nothing, if `Reconnected` follows. |
| `Could not read the heatpump's status or configuration` | Nothing, if it is occasional. Readings continue, and it is tried again after 5 minutes. |
| `Processing took longer than scan interval` | Nothing, if it is occasional. Otherwise increase `scan_interval`. |
| `Response code: 401` | The API key is wrong. New readings are not kept until it is corrected, even with `retry_failed_uploads`. |
| `Failed to upload to Emoncms destination ...` | Check that the server is running and that `url` is right. |
| `Uploads to ... are slow` | The server takes too long to answer. Other servers are not affected. |
| `No value found for ...` | The heatpump did not report this value. If it always happens, correct or remove that line in `export_rules`. |

If nothing is written to the log at all, see `sudo docker logs airatoemoncms`.

## Upgrading from older versions

These are needed once, when coming from a version before 2026.12.28.

### Renamed values

pyairahome 3.0.0 renamed three values used by the `verbose` rule. In `config/airatoemoncms.yml`, change `ambient_temp_avarage_1_h`, `ambient_temp_avarage_3_h` and `ambient_temp_avarage_24_h` to `ambient_temp_avarage_1h`, `ambient_temp_avarage_3h` and `ambient_temp_avarage_24h`. The spelling "avarage" is correct here.

### Input names with a leading space

Older versions created inputs such as `" heatpump_flowT"` on a local Emoncms, which kept the space after each comma ([emoncms issue 641](https://github.com/emoncms/emoncms/issues/641)). The names are now clean, so existing inputs stop updating until they are renamed. emoncms.org is not affected.

The tool below renames inputs and feeds in place, which keeps their history. It needs Python with PyYAML (`sudo apt install python3-yaml`), and it saves a list of the old names first. Run it with the app stopped:

```bash
/usr/bin/python3 tools/clean_input_names.py          # only shows what would change
sudo docker-compose build
sudo docker-compose down
/usr/bin/python3 tools/clean_input_names.py --apply
sudo docker-compose up -d
```

### One large log file

Older versions wrote everything to one file. To split a copy of it into monthly files:

```bash
python3 tools/split_log.py OLD_LOG OUTPUT_DIR
```

The original is not changed.

## Development

The code is copied into the image, so changes only take effect after a build.

| File in `app/` | Purpose |
| --- | --- |
| `airatoemoncms.py` | Main program: connects, reads and reconnects |
| `config.py` | Loads and checks the configuration |
| `calculations.py` | Heat output and other calculated values |
| `emoncms.py` | Selects the values to send and posts them |
| `uploader.py` | One background thread per server |
| `upload_queue.py` | Stores readings that could not be uploaded |
| `snapshot.py` | Writes `data/heatpump.json` |
| `monthly_log.py`, `log_format.py` | Log files and their format |

The tests use a simulated heatpump and Emoncms server, so they need neither Bluetooth nor a real server:

```bash
python3 -m venv ~/airatoemoncms-venv
~/airatoemoncms-venv/bin/pip install -r requirements.txt pytest
~/airatoemoncms-venv/bin/python -m pytest tests
```

`tests/data/golden.json` holds the results of the original calculations. Only regenerate it when the calculations are changed on purpose.

## Disclaimer

### This app uses pyairahome library with the following disclaimer

**PyAiraHome** is an independent, open-source software library developed for interacting with Aira Home heat pumps via their app gRPC APIs and Bluetooth Low Energy protocols. This project is **not affiliated with, endorsed by, sponsored by, or associated with** Aira Home or any of its subsidiaries, affiliates, or partners.

#### Important Legal Notice

- 🔒 This project is **not an official product** of Aira Home
- ⚖️ Use of this library does **not imply any compatibility, support, or approval** from Aira Home
- 🏷️ All trademarks, service marks, and company names mentioned herein are the **property of their respective owners**
- ⚠️ **Use of this library is at your own risk** - I'm not responsible for any damages, malfunctions, warranty voids, or issues arising from its use
- 🛡️ This software is provided **"AS IS"** without warranty of any kind, express or implied
- 🔍 No proprietary code, trade secrets, or copyrighted materials from Aira Home have been used in the development of this library.

**By using this library, you acknowledge that you understand and accept these terms and any associated risks.**

### This app

In addition to the disclaimer above.

- This App is **not an official product** of Aira Home
- Use of this App does **not imply any compatibility, support, or approval** from Aira Home
- All trademarks, service marks, and company names mentioned herein are the **property of their respective owners**
- **Use of this App is at your own risk** - I'm not responsible for any damages, malfunctions, warranty voids, or issues arising from its use
- This software is provided **"AS IS"** without warranty of any kind, express or implied
- No proprietary code, trade secrets, or copyrighted materials from Aira Home have been used in the development of this App.
