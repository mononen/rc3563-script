# rc3563-script

Terminal app for measuring battery cells with an RC3563 internal-resistance meter over its USB serial port. It shows the meter live, records stable resistance readings for each cell, and appends every finished cell to `cells.csv`.

## Setup

Requires Python 3.9+.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

On Windows, use `.venv\Scripts\pip` and `.venv\Scripts\python` instead.

### Serial port access on Linux

The meter's USB adapter (CH340) appears as `/dev/ttyUSB0`, which only the `dialout` group can open. Pick one of these:

- **Join `dialout`**, then log out and back in:

  ```bash
  sudo usermod -aG dialout $USER
  ```

  On Fedora Atomic desktops (Silverblue, Bazzite, …), `dialout` is defined in `/usr/lib/group`, so copy it into `/etc/group` before running `usermod`:

  ```bash
  grep '^dialout:' /usr/lib/group | sudo tee -a /etc/group
  ```

- **Add a udev rule** that gives the logged-in desktop user access. It takes effect right away:

  ```bash
  echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="7523", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/70-rc3563.rules
  sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=tty
  ```

## Usage

```bash
.venv/bin/python main.py /dev/ttyUSB0    # Linux
.venv\Scripts\python main.py COM3        # Windows
```

| Key | Action |
|---|---|
| `c` | save the current cell and start the next one |
| `q` / Ctrl-C | save any unfinished cell and quit |

A reading is recorded once the meter shows the same resistance for 6 packets in a row (about 1.3 s). After each reading, lift the probes. The next reading is accepted once the meter's voltage has dropped below 2 V. After 4 readings, the cell is saved and the next one starts automatically.

The status panel at the top of the screen tells you what to do next:

| Status | Meaning |
|---|---|
| READY / NEXT CELL | put the probes on the cell |
| MEASURING | waiting for the reading to settle |
| LIFT PROBES | reading recorded, take the probes off |
| RESETTING | probes are off, waiting for the meter voltage to drop |
| PROBE AGAIN | take the next reading of the same cell |
| NO SIGNAL | no data from the meter, check that it's on and connected |

## Output

Each cell becomes one line in `cells.csv`, in the directory you run the app from. The file is appended to on every run. Each line holds the cell's voltage at its first reading, followed by its resistance readings:

```
3.6012, 12.3456, 12.3501, 12.3389, 12.3420,
```

## Settings

Edit the constants at the top of `main.py`:

| Constant | Default | Meaning |
|---|---|---|
| `READINGS_PER_CELL` | `4` | readings before moving on to the next cell |
| `STABLE_SAMPLES` | `6` | identical packets in a row needed to record a reading |
| `RESET_VOLTAGE` | `2.0` | meter voltage (V) below which the probes count as lifted |
| `OUTFILE` | `cells.csv` | output file |
