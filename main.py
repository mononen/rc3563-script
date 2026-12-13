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
PACKET_LEN = 10
RESET_VOLTAGE = 2.0 # probes count as lifted once the meter's voltage decays below this
READINGS_PER_CELL = 4 # move on to the next cell automatically after this many stabilized readings
STABLE_SAMPLES = 6 # a reading is accepted once this many packets in a row show the same resistance
SIGNAL_TIMEOUT = 1.0 # seconds without a packet before the meter counts as disconnected
ON_CELL = 0x05 # resistance display code while the probes are on a cell
PACKET = struct.Struct('<BB3sBB3s')


# non-blocking single-key reads from the terminal (replaces the `keyboard` lib, which needs root on linux)
if os.name == 'nt':
	import msvcrt

	@contextmanager
	def key_reader():
		yield lambda: msvcrt.getwch().lower() if msvcrt.kbhit() else None
else:
	import select
	import termios
	import tty

	@contextmanager
	def key_reader():
		fd = sys.stdin.fileno()
		old_attrs = termios.tcgetattr(fd)
		tty.setcbreak(fd) # keys arrive immediately and aren't echoed
		try:
			yield lambda: os.read(fd, 1).decode(errors='ignore').lower() if select.select([fd], [], [], 0)[0] else None
		finally:
			termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


# how many of the most recent samples are identical to the last one
def stable_count(samples):
	count = 0
	for x in reversed(samples):
		if x != samples[-1]:
			break
		count += 1
	return count


# the meter streams 10-byte packets with no header; a gap in the stream marks a packet boundary
def sync_to_packet_boundary(ser):
	timeout = ser.timeout
	ser.timeout = 0.02
	while ser.read(1):
		pass
	ser.timeout = timeout


# returns (r_disp_code, resistance, voltage); voltage is None when the meter shows OL
def parse_packet(pkt):
	status_disp, r_range_code, r_disp, sign_code, v_range_code, v_disp = PACKET.unpack(pkt)

	if sign_code == 1:
		sign_multiplier = 1.0
	elif sign_code == 0:
		sign_multiplier = -1.0
	else:
		raise ValueError(f"unknown sign code {sign_code:#x}")

	resistance = int.from_bytes(r_disp, 'little') / 1e4
	r_disp_code = (status_disp & 0xF0) >> 4

	voltage = sign_multiplier * int.from_bytes(v_disp, 'little') / 1e4
	if status_disp & 0x0F == 0x08:
		voltage = None # OL

	return r_disp_code, resistance, voltage


def fmt_voltage(v):
	return "OL" if v is None else str(v)


# rows already in the output file, as (voltage, [resistances]) strings, so numbering continues across sessions
def load_saved(path):
	try:
		with open(path) as f:
			lines = f.read().splitlines()
	except FileNotFoundError:
		return []
	saved = []
	for line in lines:
		fields = [x.strip() for x in line.split(',') if x.strip()]
		if fields:
			saved.append((fields[0], fields[1:]))
	return saved


class Tester:
	def __init__(self, outfile, saved):
		self.outfile = outfile
		self.saved = saved
		self.session_saved = 0
		self.readings = [] # accepted resistances for the current cell
		self.cell_voltage = None # voltage at the cell's first accepted reading
		self.samples = [] # raw resistances while the probes are on the cell
		self.sample_voltages = []
		self.armed = True # False after a reading until the probes are lifted and the meter decays
		self.r_code = None
		self.resistance = None
		self.voltage = None
		self.last_packet = None
		self.events = deque(maxlen=50)

	@property
	def cell_number(self):
		return len(self.saved) + 1

	def log(self, message):
		self.events.appendleft(f"{time.strftime('%H:%M:%S')}  {message}")

	def feed(self, r_code, resistance, voltage, now):
		self.r_code, self.resistance, self.voltage, self.last_packet = r_code, resistance, voltage, now
		on_cell = r_code == ON_CELL

		if not self.armed:
			# wait until the probes are lifted off the cell && voltage of the meter decays below RESET_VOLTAGE
			if not on_cell and voltage is not None and voltage < RESET_VOLTAGE:
				self.armed = True
			return

		if not on_cell: # probes lifted before the reading settled, start over on the next contact
			del self.samples[:]
			del self.sample_voltages[:]
			return

		self.samples.append(resistance)
		self.sample_voltages.append(voltage)
		if stable_count(self.samples) < STABLE_SAMPLES:
			return

		if not self.readings: # first reading of this cell sets its voltage
			self.cell_voltage = self.sample_voltages[-1]
		self.readings.append(self.samples[-1])
		self.log(f"cell #{self.cell_number} reading {len(self.readings)}/{READINGS_PER_CELL}: {self.samples[-1]}")
		del self.samples[:]
		del self.sample_voltages[:]
		self.armed = False

		if len(self.readings) >= READINGS_PER_CELL: # cell is done, move on
			self.next_cell()

	# write the current cell to the output file and start a new one
	def next_cell(self):
		if not self.readings:
			self.log("no readings yet, nothing to save")
			return
		voltage = fmt_voltage(self.cell_voltage)
		readings = [str(r) for r in self.readings]
		self.outfile.write("".join(f"{x}, " for x in [voltage] + readings) + "\n")
		self.outfile.flush()
		self.log(f"saved cell #{self.cell_number}: {voltage} V, {len(readings)} readings")
		self.saved.append((voltage, readings))
		self.session_saved += 1
		del self.readings[:]
		self.cell_voltage = None

	# (headline, detail, style) for the big status panel
	def phase(self, now):
		if self.last_packet is None or now - self.last_packet > SIGNAL_TIMEOUT:
			return "NO SIGNAL", "no data from the meter, check that it's on and connected", "bold white on red3"
		on_cell = self.r_code == ON_CELL
		if not self.armed:
			if on_cell:
				if self.readings:
					detail = f"reading {len(self.readings)}/{READINGS_PER_CELL} recorded: {self.readings[-1]}"
				else:
					detail = f"cell #{self.cell_number - 1} saved"
				return "LIFT PROBES", detail, "bold black on dark_orange"
			return "RESETTING", f"meter at {fmt_voltage(self.voltage)} V, waiting for < {RESET_VOLTAGE} V", "bold white on blue"
		if on_cell:
			steady = min(stable_count(self.samples), STABLE_SAMPLES) if self.samples else 0
			bar = "●" * steady + "○" * (STABLE_SAMPLES - steady)
			return "MEASURING", f"{self.resistance}   {bar}", "bold black on yellow"
		if self.readings:
			return "PROBE AGAIN", f"reading {len(self.readings) + 1}/{READINGS_PER_CELL} for cell #{self.cell_number}", "bold white on green4"
		headline = "NEXT CELL" if self.session_saved else "READY"
		return headline, f"probe cell #{self.cell_number}", "bold white on green4"


def render(tester, port):
	now = time.monotonic()
	headline, detail, style = tester.phase(now)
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
	for i in range(len(tester.saved) - 1, -1, -1): # newest first, so a short terminal crops the oldest
		voltage, readings = tester.saved[i]
		saved.add_row(str(i + 1), voltage, "  ".join(readings))

	layout = Layout()
	layout.split_column(
		Layout(Panel(Align.center(status, vertical="middle"), style=style, title="RC3563 cell tester"), name="status", size=7),
		Layout(name="body", ratio=1),
		Layout(Panel(Text("\n".join(tester.events), style="dim"), title="log"), name="log", size=8),
		Layout(Text(f" c next cell   q quit   ·   {port}   ·   {OUTFILE}   ·   auto-advance after {READINGS_PER_CELL} readings", style="reverse"), name="footer", size=1),
	)
	layout["body"].split_row(
		Layout(Panel(meter, title="meter"), ratio=1),
		Layout(Panel(cell, title=f"cell #{tester.cell_number}"), ratio=1),
		Layout(Panel(saved, title=f"saved ({tester.session_saved} this session)"), ratio=2),
	)
	return layout


def main():
	if len(sys.argv) != 2:
		sys.exit(f"usage: {sys.argv[0]} <serial port, e.g. /dev/ttyUSB0 or COM3>")
	port = sys.argv[1]

	saved = load_saved(OUTFILE)
	try:
		ser = serial.Serial(port, 115200, timeout=0.2)
	except serial.SerialException as e:
		sys.exit(f"could not open {port}: {e}")

	with ser, open(OUTFILE, "a") as outfile, key_reader() as read_key, \
			Live(screen=True, auto_refresh=False) as live:
		tester = Tester(outfile, saved)
		sync_to_packet_boundary(ser)
		try:
			while True:
				key = read_key()
				if key == 'q':
					break
				if key == 'c':
					tester.next_cell()

				pkt = ser.read(PACKET_LEN)
				if len(pkt) == PACKET_LEN:
					try:
						tester.feed(*parse_packet(pkt), time.monotonic())
					except ValueError as e:
						tester.log(f"{e}, resyncing")
						sync_to_packet_boundary(ser)
				elif pkt: # timed out mid-packet, realign on the next packet
					sync_to_packet_boundary(ser)

				live.update(render(tester, port), refresh=True)
		except KeyboardInterrupt:
			pass
		if tester.readings: # don't lose a partially measured cell on quit
			tester.next_cell()

	print(f"saved {tester.session_saved} cell(s) to {OUTFILE}")


if __name__ == '__main__':
	main()
