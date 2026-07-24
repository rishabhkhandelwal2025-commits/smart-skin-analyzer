"""
Smart Skin Analyzer - Serial Bridge Server
==========================================
Reads Arduino serial output and serves it on localhost:8765

INSTALL:  pip install pyserial
RUN:      python serial_bridge.py
STOP:     Ctrl+C

Endpoints:
  GET  /ports    -> list available COM ports
  POST /connect  -> body: {"port": "COM7"}
  GET  /data     -> latest sensor readings
  GET  /status   -> connection status
"""

import serial
import serial.tools.list_ports
import threading
import time
import re
import sys
from http.server import HTTPServer, BaseHTTPRequestHandler
import json

BAUD      = 115200
HTTP_PORT = 8765

latest_data = {
    "temperature":   None,
    "humidity":      None,
    "moisture_raw":  None,
    "skin_moisture": None,
    "skin_type":     None,
    "dht_error":     False,
    "timestamp":     None,
}

conn_status = {
    "port":      None,
    "connected": False,
    "error":     None,
}

data_lock    = threading.Lock()
state_lock   = threading.Lock()
_ser         = None
_target_port = None
_stop_event  = threading.Event()


# ─── helpers ──────────────────────────────────────────────────────────────────

def _safe_close(ser):
    if ser is None:
        return
    try:
        ser.cancel_read()
    except Exception:
        pass
    try:
        ser.close()
    except Exception:
        pass


def _set_status(port, connected, error=None):
    with data_lock:
        conn_status["port"]      = port
        conn_status["connected"] = connected
        conn_status["error"]     = error


def _friendly_error(msg):
    """Return a plain-English hint for common serial errors."""
    if "Access is denied" in msg or "PermissionError" in msg:
        return "Port is in use — close Arduino IDE Serial Monitor, then reconnect."
    if "FileNotFoundError" in msg or "cannot find the file" in msg:
        return "Port disappeared — unplug & replug the ESP32, then click Refresh + Connect."
    if "could not open port" in msg:
        return "Cannot open port — make sure ESP32 is plugged in and no other app is using it."
    return msg


def _parse_line(line):
    with data_lock:
        if "DHT11 ERROR" in line:
            latest_data["dht_error"]   = True
            latest_data["temperature"] = None
            latest_data["humidity"]    = None
            return

        m = re.match(r"Temperature\s*:\s*([\d.]+)", line)
        if m:
            latest_data["temperature"] = float(m.group(1))
            latest_data["dht_error"]   = False

        m = re.match(r"Humidity\s*:\s*([\d.]+)", line)
        if m:
            latest_data["humidity"] = float(m.group(1))

        m = re.match(r"Moisture Raw\s*:\s*(\d+)", line)
        if m:
            latest_data["moisture_raw"] = int(m.group(1))

        m = re.match(r"Skin Moisture\s*:\s*(\d+)", line)
        if m:
            latest_data["skin_moisture"] = int(m.group(1))

        m = re.match(r"Skin Type\s*:\s*(\w+)", line)
        if m:
            latest_data["skin_type"] = m.group(1)
            latest_data["timestamp"] = time.strftime("%H:%M:%S")


# ─── reader thread ─────────────────────────────────────────────────────────────

def _reader_loop():
    global _ser, _target_port

    while not _stop_event.is_set():

        with state_lock:
            port = _target_port

        if not port:
            time.sleep(0.4)
            continue

        # ── open port ──────────────────────────────────────────────
        ser = None
        try:
            ser = serial.Serial(port, BAUD, timeout=3)
        except serial.SerialException as exc:
            raw = str(exc)
            hint = _friendly_error(raw)
            print(f"[ERROR] {hint}")
            _set_status(port, False, hint)
            _safe_close(ser)
            # wait, then retry — unless port changed
            for _ in range(20):                  # 2 s in 0.1 s steps
                if _stop_event.is_set():
                    return
                with state_lock:
                    if _target_port != port:
                        break
                time.sleep(0.1)
            continue
        except Exception as exc:
            print(f"[ERROR] Unexpected: {exc}")
            _set_status(port, False, str(exc))
            time.sleep(2)
            continue

        # ── opened OK ──────────────────────────────────────────────
        with state_lock:
            _safe_close(_ser)
            _ser = ser
        _set_status(port, True, None)
        print(f"[OK] Connected to {port} at {BAUD} baud")

        # ── read loop ──────────────────────────────────────────────
        while not _stop_event.is_set():

            # check if port was switched
            with state_lock:
                if _target_port != port:
                    break

            try:
                raw = ser.readline()
            except serial.SerialException as exc:
                hint = _friendly_error(str(exc))
                print(f"[SERIAL READ ERROR] {hint}")
                _set_status(port, False, hint)
                break
            except Exception as exc:
                # Catch *everything* — including internal Python select() errors
                # that appear in Python 3.14 when the port resets.
                if _stop_event.is_set():
                    break
                print(f"[READ ERROR] {exc}")
                _set_status(port, False, str(exc))
                break

            if not raw:
                continue

            line = raw.decode("utf-8", errors="ignore").strip()
            if line and "------" not in line:
                _parse_line(line)

        # clean up before retrying
        _safe_close(ser)
        with state_lock:
            if _ser is ser:
                _ser = None

        if not _stop_event.is_set():
            time.sleep(1)

    print("[READER] Stopped.")


# ─── public functions ──────────────────────────────────────────────────────────

def connect_port(port):
    global _target_port
    with state_lock:
        _target_port = port
    print(f"[REQUEST] Switch to {port}")
    return True, None


def list_ports():
    return [
        {"port": p.device, "desc": p.description or p.device}
        for p in sorted(serial.tools.list_ports.comports())
    ]


# ─── HTTP handler ──────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass   # suppress per-request logs

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/data":
            with data_lock:
                self._json({**latest_data, **conn_status})
        elif self.path == "/ports":
            self._json(list_ports())
        elif self.path == "/status":
            with data_lock:
                self._json(conn_status)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/connect":
            length = int(self.headers.get("Content-Length", 0))
            body   = self.rfile.read(length)
            try:
                data = json.loads(body)
                port = data.get("port", "").strip()
                if not port:
                    raise ValueError("No port specified")
                connect_port(port)
                self._json({"success": True, "port": port, "error": None})
            except Exception as exc:
                self._json({"success": False, "port": None, "error": str(exc)})
        else:
            self.send_response(404)
            self.end_headers()


# ─── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 54)
    print("  Smart Skin Analyzer — Serial Bridge")
    print(f"  http://localhost:{HTTP_PORT}")
    print("=" * 54)
    print("  TIP: Close Arduino IDE Serial Monitor first!")
    print("  STOP: Press Ctrl+C")
    print("=" * 54)

    # Start background reader thread
    reader = threading.Thread(target=_reader_loop, daemon=True)
    reader.start()

    server = HTTPServer(("localhost", HTTP_PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass   # suppress the ugly traceback on Ctrl+C
    finally:
        _stop_event.set()
        server.server_close()
        _safe_close(_ser)
        print("\n[EXIT] Server stopped cleanly. Goodbye!")
        sys.exit(0)
