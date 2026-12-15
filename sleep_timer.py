"""
Sleep Timer for Windows (PyQt6) with a CPU temperature gauge

Puts the computer to sleep after a countdown (default 30 minutes).
KEEP THE WINDOW OPEN (minimizing is fine) - closing it cancels the sleep.

Idle sleep: tick the checkbox to also sleep automatically once the CPU has
stayed below 40 C (idle) for a set number of minutes. Whichever happens first
(timer or idle) puts the PC to sleep.

Temperature: Windows has no simple built-in CPU sensor API, so the gauge uses
  1. LibreHardwareMonitor (run it as admin, with Options > Remote Web Server >
     Run enabled; older versions' WMI is also supported) - the real CPU
     temperature, used for idle sleep
  2. The ACPI thermal zone - a motherboard sensor that is often stuck at a fixed
     value, so it is shown as "unverified" and never used for idle sleep

Install:  pip install PyQt6
Run:      python sleep_timer.py
"""

import ctypes
import json
import re
import subprocess
import sys
import time
import urllib.request

from PyQt6.QtCore import QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QHBoxLayout, QLabel, QLayout, QProgressBar, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

CREATE_NO_WINDOW = 0x08000000
IDLE_TEMP_C = 40  # below this the CPU counts as idle
LHM_URL = "http://127.0.0.1:8085/data.json"  # LibreHardwareMonitor Remote Web Server

PS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
foreach ($ns in 'root/LibreHardwareMonitor','root/OpenHardwareMonitor') {
  $all = Get-CimInstance -Namespace $ns -ClassName Sensor |
         Where-Object { $_.SensorType -eq 'Temperature' -and
                        $_.Identifier -match '/(intelcpu|amdcpu)/' -and $_.Value -gt 0 }
  if ($all) {
    $pref = $all | Where-Object { $_.Name -match 'Package|Tctl|Tdie' } | Select-Object -First 1
    if ($pref) { $v = $pref.Value } else { $v = ($all | Measure-Object -Property Value -Maximum).Maximum }
    "LHM|$v"; exit
  }
}
$t = Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature
if ($t) {
  $v = [math]::Round((($t | Measure-Object -Property CurrentTemperature -Maximum).Maximum / 10) - 273.15, 1)
  "ACPI|$v"; exit
}
'NA'
"""


def read_lhm_web():
    """CPU temperature from LibreHardwareMonitor's Remote Web Server, or None."""
    try:
        with urllib.request.urlopen(LHM_URL, timeout=2) as r:
            root = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None

    temps = []  # (sensor name, degrees C)

    def walk(node, in_cpu):
        icon = (node.get("ImageURL") or "").lower()
        sid = (node.get("SensorId") or "").lower()
        in_cpu = in_cpu or "cpu" in icon or "/intelcpu/" in sid or "/amdcpu/" in sid
        children = node.get("Children") or []
        for child in children:
            walk(child, in_cpu)
        if children or not in_cpu:
            return
        name, val = node.get("Text", ""), (node.get("Value") or "").strip()
        m = re.search(r"-?\d+(?:[.,]\d+)?", val)
        if not m or not val.endswith(("C", "F")):
            return  # not a temperature (loads, clocks, power end in %, MHz, W...)
        if re.search(r"tjmax|distance|margin", name, re.I):
            return
        v = float(m.group().replace(",", "."))
        if val.endswith("F"):
            v = (v - 32) * 5 / 9
        if 0 < v < 150:
            temps.append((name, v))

    try:
        walk(root, False)
    except Exception:
        return None
    if not temps:
        return None
    for name, v in temps:
        if re.search(r"package|tctl|tdie", name, re.I):
            return v
    return max(v for _, v in temps)


def read_cpu_temp():
    """Return (temperature_C, source) where source is "LHM" (real CPU sensor),
    "ACPI" (motherboard zone, often inaccurate) or (None, None)."""
    web = read_lhm_web()
    if web is not None:
        return web, "LHM"
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_SCRIPT],
            capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout.strip()
        src, val = out.split("|", 1)
        value = float(val.replace(",", "."))
        if src in ("LHM", "ACPI") and 0 < value < 150:
            return value, src
    except Exception:
        pass
    return None, None


class TempReader(QThread):
    """Polls the temperature in the background so the UI never freezes."""
    reading = pyqtSignal(object)  # (temp or None, source or None)

    def __init__(self):
        super().__init__()
        self._running = True

    def run(self):
        while self._running:
            self.reading.emit(read_cpu_temp())
            for _ in range(30):  # ~3 s between reads, but quick to stop
                if not self._running:
                    return
                self.msleep(100)

    def stop(self):
        self._running = False
        self.wait(3000)


def sleep_now():
    # SetSuspendState(bHibernate=False, bForce=True, bWakeupEventsDisabled=False)
    ctypes.windll.powrprof.SetSuspendState(False, True, False)


class SleepTimer(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Sleep Timer")
        self.end_time = None
        self.below_since = None
        self.last_reading = (None, None)

        self.display = QLabel("30:00")
        self.display.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.display.setStyleSheet("font-size: 48px; font-weight: bold;")

        self.status = QLabel("No sleep scheduled")
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.minutes = QSpinBox()
        self.minutes.setRange(1, 1440)
        self.minutes.setValue(30)
        self.minutes.setSuffix(" min")
        self.minutes.setMinimumWidth(110)
        self.minutes.valueChanged.connect(self.update_idle_display)

        self.start_btn = QPushButton("Start")
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start)
        self.cancel_btn.clicked.connect(self.cancel)

        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self.minutes)
        row.addWidget(self.start_btn, 1)
        row.addWidget(self.cancel_btn, 1)

        # Thermometer
        self.temp_label = QLabel("CPU temperature: reading...")
        self.temp_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.temp_bar = QProgressBar()
        self.temp_bar.setRange(0, 100)
        self.temp_bar.setValue(0)
        self.temp_bar.setTextVisible(False)
        self.temp_bar.setFixedHeight(14)
        self.set_bar_color("#9e9e9e")

        # Idle auto-sleep option
        self.idle_check = QCheckBox(f"Sleep automatically when CPU is idle (below {IDLE_TEMP_C} \u00b0C)")
        self.idle_minutes = QSpinBox()
        self.idle_minutes.setRange(1, 120)
        self.idle_minutes.setValue(5)
        self.idle_minutes.setSuffix(" min")
        self.idle_minutes.setMinimumWidth(110)
        self.idle_check.toggled.connect(self.idle_toggled)
        self.idle_minutes.valueChanged.connect(self.idle_toggled)
        idle_row = QHBoxLayout()
        idle_row.addSpacing(24)
        idle_row.addWidget(QLabel("after being idle for"))
        idle_row.addWidget(self.idle_minutes)
        idle_row.addStretch(1)
        self.idle_note = QLabel("")
        self.idle_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.idle_note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(10)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)  # fit content exactly
        layout.addWidget(self.display)
        layout.addWidget(self.status)
        layout.addLayout(row)
        layout.addSpacing(8)
        layout.addWidget(self.temp_label)
        layout.addWidget(self.temp_bar)
        layout.addSpacing(8)
        layout.addWidget(self.idle_check)
        layout.addLayout(idle_row)
        layout.addWidget(self.idle_note)

        self.ticker = QTimer(self)
        self.ticker.timeout.connect(self.tick)

        self.temp_thread = TempReader()
        self.temp_thread.reading.connect(self.show_temp)
        self.temp_thread.start()

    # ---- thermometer ----
    def set_bar_color(self, color):
        self.temp_bar.setStyleSheet(
            f"QProgressBar {{ border: 1px solid #888; border-radius: 7px; }}"
            f"QProgressBar::chunk {{ background: {color}; border-radius: 6px; }}"
        )

    def idle_toggled(self, *_):
        self.below_since = None
        self.check_idle(*self.last_reading)

    def check_idle(self, temp, src):
        if not self.idle_check.isChecked():
            self.below_since = None
            self.idle_note.setText("")
            return
        if temp is None:
            self.below_since = None
            self.idle_note.setText("Idle sleep needs a temperature reading")
            return
        if src != "LHM":
            # The ACPI zone can be stuck at a fixed value, which would put the
            # PC to sleep while you are working. Only trust a real CPU sensor.
            self.below_since = None
            self.idle_note.setText(
                "Idle sleep needs LibreHardwareMonitor with its Remote Web Server running (current sensor is unreliable)"
            )
            return
        if temp >= IDLE_TEMP_C:
            self.below_since = None
            self.idle_note.setText(f"Waiting for CPU to cool below {IDLE_TEMP_C} \u00b0C")
            return
        now = time.time()
        if self.below_since is None:
            self.below_since = now
        needed = self.idle_minutes.value() * 60
        elapsed = int(now - self.below_since)
        if elapsed >= needed:
            self.below_since = None
            self.cancel()  # stop any running countdown
            self.status.setText("CPU idle - going to sleep...")
            self.idle_note.setText("")
            sleep_now()
            return
        self.idle_note.setText(f"Idle for {elapsed // 60}:{elapsed % 60:02d} of {needed // 60}:00")

    def show_temp(self, reading):
        temp, src = reading
        self.last_reading = reading
        self.check_idle(temp, src)
        if temp is None:
            self.temp_label.setText("CPU temperature: unavailable")
            self.temp_label.setToolTip(
                "Run LibreHardwareMonitor as administrator and enable "
                "Options > Remote Web Server > Run to get temperature readings."
            )
            self.temp_bar.setValue(0)
            self.set_bar_color("#9e9e9e")
            return
        if src == "ACPI":
            self.temp_label.setText(f"Board sensor: {temp:.0f} \u00b0C (unverified, may be stuck)")
            self.temp_label.setToolTip(
                "This is a generic Windows motherboard sensor, not the CPU, and it often "
                "reports a fixed value. Run LibreHardwareMonitor as administrator and enable "
                "Options > Remote Web Server > Run for the real CPU temperature."
            )
            self.temp_bar.setValue(int(min(max(temp, 0), 100)))
            self.set_bar_color("#9e9e9e")
            return
        self.temp_label.setText(f"CPU temperature: {temp:.0f} \u00b0C")
        self.temp_label.setToolTip("")
        self.temp_bar.setValue(int(min(max(temp, 0), 100)))
        if temp < 70:
            self.set_bar_color("#4caf50")   # green
        elif temp < 85:
            self.set_bar_color("#ff9800")   # orange
        else:
            self.set_bar_color("#f44336")   # red

    # ---- timer ----
    def update_idle_display(self):
        if self.end_time is None:
            self.display.setText(f"{self.minutes.value():02d}:00")

    def start(self):
        self.end_time = time.time() + self.minutes.value() * 60
        self.status.setText("Sleep scheduled (keep this app open)")
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.minutes.setEnabled(False)
        self.ticker.start(500)
        self.tick()

    def cancel(self):
        self.ticker.stop()
        self.end_time = None
        self.status.setText("Sleep cancelled")
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.minutes.setEnabled(True)
        self.update_idle_display()

    def tick(self):
        remaining = max(0, int(self.end_time - time.time()))
        h, rem = divmod(remaining, 3600)
        m, s = divmod(rem, 60)
        self.display.setText(f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}")
        if remaining == 0:
            self.ticker.stop()
            self.end_time = None
            self.status.setText("Going to sleep...")
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.minutes.setEnabled(True)
            sleep_now()

    def closeEvent(self, event):
        self.temp_thread.stop()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    w = SleepTimer()
    w.show()
    sys.exit(app.exec())
