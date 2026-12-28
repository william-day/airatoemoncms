## Description

This is a lightweight application which uses [pyairahome libary](https://github.com/Invy55/pyairahome) to pull Aira heatpump performance data via BLE and export to one or more instances of Emoncms.

Each instances may have different mappings for attributes, which can be useful when one has a local and cloud running instances.


## Requirements

This has been **only** been tested on

- Raspberry Pi 4 Model B
- Ubuntu 24.04

Emoncms instance is required, this can either be hosted locally (free) or https://emoncms.org/ (paid).

## Usage

### Bluetooth must be installed/enabled

By default Ubuntu Server 24.04 does not have Bluetooth installed. Install and enable as follows.

```bash
sudo apt install bluez
sudo systemctl start bluetooth
sudo systemctl enable bluetooth
```

### Edit configuration

Copy example config to `config/airatoemoncms.yml`

```bash
cp config/airatoemoncms.yml.example config/airatoemoncms.yml
```

Edit `config/airatoemoncms.yml`

The minimal configuration which must be changed is

- dhw_target_temp
- aira_uuid
- Emoncms api_key

One can change the attribute filter for each destination to export additional fields. Useful filters are

- minimal
- minimal_plus_buffer
- minimal_plus_buffer_and_energy_balance
- minimal_plus_and_energy_balance
- verbose

### Aira UUID

If you do not know your Aira UUID, set `SCAN` as `aira_uuid` and the results will be written to `logs/airatoemoncms.log`


### Build and run 

```bash
sudo docker-compose up --build -d
```

Newer versions would be `docker compose` but example assumes default package in Ubuntu 24.04.

### Updates

If configuration is changed, either docker-compose.yml or airatoemoncms.yml, load new state with.


```bash
sudo docker-compose down
sudo docker-compose up -d
```

If app is updated, rebuild the container as follows.

```bash
 sudo docker-compose down
 sudo docker-compose up --build --remove-orphans -d
```

#### Upgrading from pyairahome 2.x to 3.0.0

Three paths used by the `verbose` rule were renamed. In `config/airatoemoncms.yml` change `ambient_temp_avarage_1_h`, `_3_h` and `_24_h` to `ambient_temp_avarage_1h`, `_3h` and `_24h`.

#### Input names with a leading space

Older versions created inputs such as `" heatpump_flowT"` on a local Emoncms, because it kept the space after each comma ([emoncms issue 641](https://github.com/emoncms/emoncms/issues/641)). Readings are now sent as `fulljson`, which gives clean names. Rename the existing inputs once, with the app stopped, or they will no longer update.

```bash
/usr/bin/python3 tools/clean_input_names.py          # shows what would change
sudo docker-compose down
/usr/bin/python3 tools/clean_input_names.py --apply
sudo docker-compose up -d
```

### Rollback

Before an update, save the image that is known to work.

```bash
sudo docker tag "$(sudo docker inspect --format '{{.Image}}' airatoemoncms)" airatoemoncms:rollback
```

To go back to it

```bash
sudo docker-compose down
sudo docker-compose -f docker-compose.rollback.yml up -d
```

### Retry failed uploads

Set `retry_failed_uploads: true` under `settings` to keep readings that could not be uploaded. They are stored in `data/` with their original time and sent again, oldest first, once Emoncms is reachable.

- Readings are kept for up to 31 days per destination.
- Nothing more is stored when the disk has less than 500 MB free.
- Up to 10 stored readings are sent per scan, so an hour's outage takes about 7 minutes to catch up and a full month over 3 days. New readings for that destination wait their turn, so live values lag until the backlog has cleared.

Each destination is uploaded to separately in the background, so a slow or unreachable server delays neither reading the heatpump nor the other destinations.

### Logs

Logs are written to `logs/airatoemoncms.log`, which holds the current month. Finished months are kept as `logs/airatoemoncms-YYYY-MM.log` and compressed to `.log.gz` once more than three months old. Compressed logs are not deleted.

Each entry is one line, and API keys are replaced by `***`. If the app stops because of an unexpected error, the full error is logged as `CRITICAL`. Set `AIRATOEMONCMS_LOGLEVEL=DEBUG` in `docker-compose.yml` to log everything, including full error traces.

An existing large log can be split into the same monthly files. The original is not changed.

```bash
python3 tools/split_log.py logs/airatoemoncms-old.log OUTPUT_DIR
```

### Tests

The tests use a simulated heatpump and Emoncms server, so they do not need Bluetooth.

```bash
pip install -r requirements.txt pytest
python -m pytest tests
```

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
