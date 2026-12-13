"""Log battery cell measurements from an RC3563 internal-resistance meter."""

import argparse
import os
import struct
import sys
import time
from collections import deque
from contextlib import contextmanager

import serial
from rich.align import Align
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

OUTFILE = "cells.csv"
READINGS_PER_CELL = 4  # readings per cell before moving on to the next one
STABLE_SAMPLES = 6  # identical packets in a row needed to accept a reading
RESET_VOLTAGE = 2.0  # probes count as lifted once the meter's voltage decays below this
SIGNAL_TIMEOUT = 1.0  # seconds without a packet before the meter counts as disconnected

BAUD_RATE = 115200
READ_TIMEOUT = 0.2  # serial read timeout; also bounds how long a key press waits to be handled
PACKET = struct.Struct("<BB3sBB3s")  # status, R range, R value, V sign, V range, V value
ON_CELL = 0x5  # resistance display code while the probes are on a cell
VOLTAGE_OL = 0x8  # voltage display code while the meter shows OL

LOG_LINES = 6
SAVED_ROWS_SHOWN = 100  # more than any terminal fits; keeps redraws cheap


if os.name == "nt":
    import msvcrt

    @contextmanager
    def key_reader():
        """Yield a function that returns the pressed key, lowercased, or None without blocking."""
        yield lambda: msvcrt.getwch().lower() if msvcrt.kbhit() else None

else:
    import select
    import termios
    import tty

    @contextmanager
    def key_reader():
        """Yield a function that returns the pressed key, lowercased, or None without blocking."""
        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)  # deliver keys immediately, without echo
        try:
            yield lambda: os.read(fd, 1).decode(errors="ignore").lower() if select.select([fd], [], [], 0)[0] else None
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


def stable_count(samples):
    """Number of trailing samples equal to the last one."""
    count = 0
    for x in reversed(samples):
        if x != samples[-1]:
            break
        count += 1
    return count


def sync_to_packet_boundary(ser):
    """Skip ahead to the start of the next packet.

    Packets have no header, so the pause between them is the only boundary marker.
    """
    timeout = ser.timeout
    ser.timeout = 0.02
    while ser.read(1):
        pass
    ser.timeout = timeout


def parse_packet(pkt):
    """Decode a packet into (resistance display code, resistance, voltage); voltage is None for OL."""
    status, _r_range, r_raw, sign, _v_range, v_raw = PACKET.unpack(pkt)
    if sign not in (0, 1):
        raise ValueError(f"unknown sign code {sign:#x}")
    resistance = int.from_bytes(r_raw, "little") / 1e4
    voltage = None
    if status & 0x0F != VOLTAGE_OL:
        voltage = (1 if sign else -1) * int.from_bytes(v_raw, "little") / 1e4
    return status >> 4, resistance, voltage


def fmt_voltage(v):
    return "OL" if v is None else str(v)


def load_saved(path):
    """Rows already in the output file as (voltage, [resistances]) strings, so numbering continues across runs."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    saved = []
    for line in lines:
        fields = [x.strip() for x in line.split(",") if x.strip()]
        if fields:
            saved.append((fields[0], fields[1:]))
    return saved


class Tester:
    """Measurement state machine: turns meter packets into per-cell readings and writes finished cells."""

    def __init__(self, outfile, saved):
        self.outfile = outfile
        self.saved = saved
        self.session_saved = 0
        self.readings = []  # accepted resistances for the current cell
        self.cell_voltage = None  # voltage at the cell's first accepted reading
        self.samples = []  # resistances since the probes touched the cell
        self.sample_voltages = []
        self.armed = True  # False after a reading, until the probes are lifted and the meter decays
        self.r_code = None
        self.resistance = None
        self.voltage = None
        self.last_packet = None
        self.events = deque(maxlen=LOG_LINES)

    @property
    def cell_number(self):
        return len(self.saved) + 1

    def log(self, message):
        self.events.appendleft(f"{time.strftime('%H:%M:%S')}  {message}")

    def feed(self, r_code, resistance, voltage, now):
        """Process one decoded packet received at monotonic time `now`."""
        self.r_code, self.resistance, self.voltage, self.last_packet = r_code, resistance, voltage, now
        on_cell = r_code == ON_CELL

        if not self.armed:
            if not on_cell and voltage is not None and voltage < RESET_VOLTAGE:
                self.armed = True
            return

        if not on_cell:  # lifted before the reading settled, start over on the next contact
            self.samples.clear()
            self.sample_voltages.clear()
            return

        self.samples.append(resistance)
        self.sample_voltages.append(voltage)
        if stable_count(self.samples) < STABLE_SAMPLES:
            return

        if not self.readings:
            self.cell_voltage = self.sample_voltages[-1]
        self.readings.append(self.samples[-1])
        self.log(f"cell #{self.cell_number} reading {len(self.readings)}/{READINGS_PER_CELL}: {self.samples[-1]}")
        self.samples.clear()
        self.sample_voltages.clear()
        self.armed = False

        if len(self.readings) >= READINGS_PER_CELL:
            self.next_cell()

    def next_cell(self):
        """Append the current cell to the output file and start a new one."""
        if not self.readings:
            self.log("no readings yet, nothing to save")
            return
        fields = [fmt_voltage(self.cell_voltage)] + [str(r) for r in self.readings]
        self.outfile.write("".join(f"{x}, " for x in fields) + "\n")
        self.outfile.flush()
        self.log(f"saved cell #{self.cell_number}: {fields[0]} V, {len(self.readings)} readings")
        self.saved.append((fields[0], fields[1:]))
        self.session_saved += 1
        self.readings.clear()
        self.cell_voltage = None

    def phase(self, now):
        """(headline, detail, style) for the status panel."""
        if self.last_packet is None or now - self.last_packet > SIGNAL_TIMEOUT:
            return "NO SIGNAL", "no data from the meter, check that it's on and connected", "bold white on red3"
        on_cell = self.r_code == ON_CELL
        if not self.armed:
            if not on_cell:
                return "RESETTING", f"meter at {fmt_voltage(self.voltage)} V, waiting for < {RESET_VOLTAGE} V", "bold white on blue"
            if self.readings:
                detail = f"reading {len(self.readings)}/{READINGS_PER_CELL} recorded: {self.readings[-1]}"
            else:
                detail = f"cell #{self.cell_number - 1} saved"
            return "LIFT PROBES", detail, "bold black on dark_orange"
        if on_cell:
            steady = min(stable_count(self.samples), STABLE_SAMPLES) if self.samples else 0
            bar = "●" * steady + "○" * (STABLE_SAMPLES - steady)
            return "MEASURING", f"{self.resistance}   {bar}", "bold black on yellow"
        if self.readings:
            detail = f"reading {len(self.readings) + 1}/{READINGS_PER_CELL} for cell #{self.cell_number}"
            return "PROBE AGAIN", detail, "bold white on green4"
        headline = "NEXT CELL" if self.session_saved else "READY"
        return headline, f"probe cell #{self.cell_number}", "bold white on green4"


def render(tester, port):
    headline, detail, style = tester.phase(time.monotonic())
    status = Text(justify="center")
    status.append(" ".join(headline) + "\n\n", style="bold")
    status.append(detail)

    have_data = tester.last_packet is not None
    meter = Table.grid(padding=(0, 2))
    meter.add_row("R", str(tester.resistance) if have_data else "—")
    meter.add_row("V", f"{fmt_voltage(tester.voltage)} V" if have_data else "—")
    meter.add_row("probes", ("on cell" if tester.r_code == ON_CELL else "off") if have_data else "—")
    meter.add_row("reset below", f"{RESET_VOLTAGE} V")

    cell = Table.grid(padding=(0, 2))
    cell.add_row("V", f"{fmt_voltage(tester.cell_voltage)} V" if tester.readings else "—")
    for i in range(READINGS_PER_CELL):
        if i < len(tester.readings):
            cell.add_row(str(i + 1), str(tester.readings[i]))
        else:
            cell.add_row(Text(str(i + 1), style="dim"), Text("—", style="dim"))

    saved = Table(box=None, padding=(0, 1), expand=True)
    saved.add_column("#", justify="right", style="dim")
    saved.add_column("V")
    saved.add_column("readings")
    first_shown = max(0, len(tester.saved) - SAVED_ROWS_SHOWN)
    for i in range(len(tester.saved) - 1, first_shown - 1, -1):  # newest first, so a short terminal crops the oldest
        voltage, readings = tester.saved[i]
        saved.add_row(str(i + 1), voltage, "  ".join(readings))

    footer = f" c next cell   q quit   ·   {port}   ·   {OUTFILE}   ·   auto-advance after {READINGS_PER_CELL} readings"
    layout = Layout()
    layout.split_column(
        Layout(Panel(Align.center(status, vertical="middle"), style=style, title="RC3563 cell tester"), size=7),
        Layout(name="body"),
        Layout(Panel(Text("\n".join(tester.events), style="dim"), title="log"), size=LOG_LINES + 2),
        Layout(Text(footer, style="reverse"), size=1),
    )
    layout["body"].split_row(
        Layout(Panel(meter, title="meter")),
        Layout(Panel(cell, title=f"cell #{tester.cell_number}")),
        Layout(Panel(saved, title=f"saved ({tester.session_saved} this session)"), ratio=2),
    )
    return layout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="serial port, e.g. /dev/ttyUSB0 or COM3")
    port = parser.parse_args().port

    saved = load_saved(OUTFILE)
    try:
        ser = serial.Serial(port, BAUD_RATE, timeout=READ_TIMEOUT)
    except serial.SerialException as e:
        sys.exit(f"could not open {port}: {e}")

    error = None
    with ser, open(OUTFILE, "a") as outfile, key_reader() as read_key, Live(screen=True, auto_refresh=False) as live:
        tester = Tester(outfile, saved)
        sync_to_packet_boundary(ser)
        try:
            while True:
                key = read_key()
                if key == "q":
                    break
                if key == "c":
                    tester.next_cell()

                pkt = ser.read(PACKET.size)
                if len(pkt) == PACKET.size:
                    try:
                        tester.feed(*parse_packet(pkt), time.monotonic())
                    except ValueError as e:
                        tester.log(f"{e}, resyncing")
                        sync_to_packet_boundary(ser)
                elif pkt:  # timed out mid-packet
                    sync_to_packet_boundary(ser)

                live.update(render(tester, port), refresh=True)
        except KeyboardInterrupt:
            pass
        except serial.SerialException as e:  # meter unplugged or port taken over
            error = e
        if tester.readings:  # keep a partially measured cell
            tester.next_cell()

    print(f"saved {tester.session_saved} cell(s) to {OUTFILE}")
    if error:
        sys.exit(f"serial error: {error}")


if __name__ == "__main__":
    main()
