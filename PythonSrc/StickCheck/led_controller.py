import serial
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import List, Optional
from dataclasses import dataclass

log = logging.getLogger(__name__)

_HEX_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_VERSION_RE = re.compile(r"GS:(\d+)")
# Firmware protocol version that understands "S:RRGGBB" (solid colour)
SOLID_COLOR_PROTOCOL = 2
# Firmware that did not answer the version question is asked again after this
# long: it also stays silent while it is busy with a celebration.
LEGACY_RECHECK_SECONDS = 300


@dataclass
class LEDConfig:
    serial_port: str = "/dev/serial0"  # Default UART on Raspberry Pi
    baud_rate: int = 115200
    timeout: float = 1.0


class LEDController:
    def __init__(self, config: LEDConfig = None, team_colors_path: str = None):
        self.config = config or LEDConfig()
        self._serial: Optional[serial.Serial] = None
        self._team_colors: dict = {}
        # Several threads (scheduler, status LED, Bluetooth server) share this
        # controller; serialize every access to the port.
        self._lock = threading.RLock()
        # Protocol version the connected firmware reported; None = not asked
        # yet on this connection.
        self._firmware_protocol: Optional[int] = None
        self._firmware_checked_at = 0.0
        self._load_team_colors(team_colors_path)
    
    def _load_team_colors(self, path: str = None) -> None:
        if path is None:
            # Default to team_colors.json in project root
            path = Path(__file__).parent.parent / "team_colors.json"
        else:
            path = Path(path)
        
        try:
            with open(path, 'r') as f:
                self._team_colors = json.load(f)
            log.info(f"Loaded colors for {len(self._team_colors)} teams")
        except FileNotFoundError:
            log.error(f"Team colors file not found: {path}")
            self._team_colors = {}
        except json.JSONDecodeError as e:
            log.error(f"Invalid JSON in team colors file: {e}")
            self._team_colors = {}
    
    def connect(self) -> bool:
        with self._lock:
            return self._connect_locked()

    def _connect_locked(self) -> bool:
        if self.is_connected():
            return True
        try:
            self._serial = serial.Serial(
                port=self.config.serial_port,
                baudrate=self.config.baud_rate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=self.config.timeout
            )
            self._firmware_protocol = None
            log.info(f"Connected to ESP32 on {self.config.serial_port}")
            return True
        except serial.SerialException as e:
            log.error(f"Failed to connect to ESP32: {e}")
            return False
    
    def disconnect(self) -> None:
        with self._lock:
            if self._serial and self._serial.is_open:
                try:
                    self._serial.close()
                except Exception as e:
                    log.debug(f"Error closing serial port: {e}")
                log.info("Disconnected from ESP32")
    
    def is_connected(self) -> bool:
        return self._serial is not None and self._serial.is_open
    
    def known_teams(self) -> List[str]:
        """Team abbreviations we have colors for (empty if the colors file failed to load)."""
        return sorted(self._team_colors.keys())

    def get_team_colors(self, team_abbr: str) -> List[str]:
        colors = self._team_colors.get(team_abbr.upper(), [])
        if not colors:
            log.warning(f"No colors found for team: {team_abbr}")
        return colors
    
    def _send_command(self, command: str, retry: bool = True) -> bool:
        # One command at a time: the scheduler, the status LED and the
        # Bluetooth server all write to this port from their own threads.
        with self._lock:
            if not self.is_connected():
                log.warning("Not connected to ESP32, attempting to connect...")
                if not self._connect_locked():
                    return False

            try:
                # Ensure command ends with newline
                if not command.endswith('\n'):
                    command += '\n'

                self._serial.write(command.encode('utf-8'))
                self._serial.flush()
                log.debug(f"Sent command: {command.strip()}")
                return True
            except (serial.SerialException, OSError) as e:
                log.error(f"Failed to send command: {e}")
                # Disconnect and retry once on I/O error
                self.disconnect()
                if retry:
                    log.info("Reconnecting and retrying command...")
                    return self._send_command(command, retry=False)
                return False

    def _query_firmware_protocol_locked(self, timeout: float = 1.0) -> int:
        """
        Ask the firmware which protocol it speaks ("V" -> "GS:<n>").
        Firmware from before the question existed does not answer: that is
        protocol 1.
        """
        try:
            self._serial.reset_input_buffer()
            self._serial.write(b"V\n")
            self._serial.flush()
            original_timeout = self._serial.timeout
            self._serial.timeout = timeout
            try:
                deadline = time.monotonic() + timeout
                # The ESP32 prints boot noise on this UART; skip a few lines.
                for _ in range(4):
                    raw = self._serial.readline()
                    match = _VERSION_RE.search(bytes(raw).decode("utf-8", errors="ignore"))
                    if match:
                        return int(match.group(1))
                    if not raw or time.monotonic() >= deadline:
                        break
            finally:
                self._serial.timeout = original_timeout
        except Exception as e:
            log.debug(f"Could not read firmware version: {e}")
        return 1

    def supports_solid(self) -> bool:
        """True if the firmware has the solid-colour command (asked once per connection)."""
        with self._lock:
            if not self.is_connected() and not self._connect_locked():
                return False
            now = time.monotonic()
            stale = (self._firmware_protocol is not None
                     and self._firmware_protocol < SOLID_COLOR_PROTOCOL
                     and now - self._firmware_checked_at >= LEGACY_RECHECK_SECONDS)
            if self._firmware_protocol is None or stale:
                previous = self._firmware_protocol
                self._firmware_protocol = self._query_firmware_protocol_locked()
                self._firmware_checked_at = now
                if self._firmware_protocol != previous:
                    log.info(f"ESP32 firmware protocol version {self._firmware_protocol}")
            return self._firmware_protocol >= SOLID_COLOR_PROTOCOL

    def show_color(self, hex_color: str) -> bool:
        """
        Light the whole strip in one colour (status indication). "000000"
        turns it off.

        Current firmware holds the colour until the next command. Older
        firmware only has the celebration command, which blinks and chases
        for about ten seconds; callers pace themselves with supports_solid().
        """
        if not isinstance(hex_color, str) or not _HEX_COLOR_RE.match(hex_color):
            log.warning(f"Ignoring malformed colour: {hex_color!r}")
            return False
        if hex_color == "000000":
            return self.idle()
        with self._lock:
            prefix = "S" if self.supports_solid() else "C"
            return self._send_command(f"{prefix}:{hex_color.upper()}")

    def celebrate(self, team_abbr: str) -> bool:
        colors = self.get_team_colors(team_abbr)
        if not colors:
            log.error(f"Cannot celebrate: no colors for team {team_abbr}")
            return False
        
        # Format: C:RRGGBB,RRGGBB,...
        color_string = ",".join(colors)
        command = f"C:{color_string}"
        
        log.info(f"Triggering celebration for {team_abbr}: {command}")
        return self._send_command(command)
    
    def idle(self) -> bool:
        log.info("Sending idle command to ESP32")
        return self._send_command("I")
    
    def ping(self, timeout: float = 2.0) -> bool:
        with self._lock:
            return self._ping_locked(timeout)

    def _ping_locked(self, timeout: float) -> bool:
        if not self.is_connected():
            log.warning("Not connected to ESP32, attempting to connect...")
            if not self._connect_locked():
                return False

        try:
            # Clear any pending data in buffer (ESP32 boot messages)
            self._serial.reset_input_buffer()
            
            # Send ping command
            self._serial.write(b"P\n")
            self._serial.flush()
            
            # Wait for PONG response
            original_timeout = self._serial.timeout
            self._serial.timeout = timeout
            
            try:
                # Read response, handling potential garbage bytes from ESP32 boot
                raw_response = self._serial.readline()
                try:
                    response = raw_response.decode('utf-8', errors='ignore').strip()
                except:
                    response = ""
                
                if "PONG" in response:
                    log.info("ESP32 health check passed")
                    return True
                else:
                    log.warning(f"ESP32 unexpected response: {response}")
                    return False
            finally:
                self._serial.timeout = original_timeout
                
        except serial.SerialException as e:
            log.error(f"ESP32 health check failed: {e}")
            return False
        except Exception as e:
            log.error(f"ESP32 health check error: {e}")
            return False
    
    def __enter__(self):
        self.connect()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()
        return False
