# rc3563-script

Terminal app for measuring battery cells with an RC3563 internal-resistance meter over its USB serial port. It shows the meter live, records stable resistance readings per cell, and appends each cell to `cells.csv`.

## Setup

Python 3.9+.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

On Windows use `.venv\Scripts\pip` and `.venv\Scripts\python`.

### Linux serial permissions

The meter shows up as `/dev/ttyUSB0` (CH340 USB serial), which only the `dialout` group can open. Either add yourself to the group and log out and back in:

```bash
sudo usermod -aG dialout $USER
```

On Fedora Atomic / Bazzite / Silverblue the group lives in `/usr/lib/group`, so copy it into `/etc/group` first:

```bash
grep '^dialout:' /usr/lib/group | sudo tee -a /etc/group
```

Or grant access to whoever is logged in at the desktop with a udev rule, no logout needed:

```bash
echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="7523", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/70-rc3563.rules
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=tty
```

## Usage

```bash
.venv/bin/python main.py /dev/ttyUSB0    # Linux
.venv\Scripts\python main.py COM3        # Windows
```

Keys: `c` saves the current cell and starts the next one, `q` (or Ctrl-C) saves any unfinished cell and quits.

The big status panel tells you what to do:

| Status | Meaning |
|---|---|
| READY / NEXT CELL | put the probes on the cell |
| MEASURING | waiting for the reading to settle |
| LIFT PROBES | reading recorded, take the probes off |
| RESETTING | probes are off, waiting for the meter voltage to drop |
| PROBE AGAIN | take the next reading of the same cell |
| NO SIGNAL | no data from the meter, check it's on and connected |

A reading is recorded once the resistance shows the same value 6 times in a row. After 4 readings the cell is saved and the next one starts automatically.

## Output

Each cell is one line in `cells.csv`, appended to on every run: the cell voltage at its first reading, then its resistance readings.

```
3.4975, 6.3291, 6.322, 6.3305, 6.3287,
```

## Settings

Constants at the top of `main.py`:

| Constant | Default | |
|---|---|---|
| `READINGS_PER_CELL` | 4 | readings before moving to the next cell |
| `STABLE_SAMPLES` | 6 | identical readings in a row needed to record one |
| `RESET_VOLTAGE` | 2.0 | meter voltage (V) below which the probes count as lifted |
| `OUTFILE` | `cells.csv` | output file |
