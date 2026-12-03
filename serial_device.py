"""Acceso exclusivo a puerto serie para láser RS-232 y trigger."""
import threading
import time
from config import LASER_RESPONSE_DELAY_SECONDS

class SerialDevice:
    def __init__(self):
        self.port = None
        self.lock = threading.RLock()

    @property
    def connected(self):
        return self.port is not None and self.port.is_open

    @property
    def port_name(self):
        return str(self.port.port) if self.connected else None

    def open(self, name, baudrate=9600, timeout=0.2):
        import serial
        self.close()
        self.port = serial.Serial(name, int(baudrate), timeout=timeout, write_timeout=1)

    def write(self, data):
        if not self.connected:
            raise RuntimeError("El puerto no está conectado")
        if isinstance(data, str):
            data = data.encode("ascii")
        with self.lock:
            self.port.write(data)
            self.port.flush()

    def query_laser(self, command):
        """Lee respuesta del láser; lógica de final de ráfaga reconstruida del video."""
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        with self.lock:
            self.port.reset_input_buffer()
            self.port.write((command + "\r").encode("ascii"))
            self.port.flush()
            started = time.monotonic()
            deadline = started + max(0.5, float(self.port.timeout or 0) * 2)
            response = bytearray()
            last_byte_at = None
            while time.monotonic() < deadline:
                waiting = int(self.port.in_waiting)
                if waiting:
                    response.extend(self.port.read(waiting))
                    last_byte_at = time.monotonic()
                elif response and last_byte_at and time.monotonic() - last_byte_at > LASER_RESPONSE_DELAY_SECONDS:
                    break
                else:
                    time.sleep(0.005)
            return response.decode("ascii", errors="replace").strip()

    def query_laser_raw(self, command, expected_bytes, timeout=1.0):
        """Envía una consulta ASCII y recibe una respuesta binaria de tamaño fijo."""
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        expected_bytes = int(expected_bytes)
        with self.lock:
            self.port.reset_input_buffer()
            self.port.write((command + "\r").encode("ascii"))
            self.port.flush()
            deadline = time.monotonic() + float(timeout)
            response = bytearray()
            previous_timeout = self.port.timeout
            bounded_timeout = max(0.001, float(timeout))
            if previous_timeout is not None:
                bounded_timeout = min(float(previous_timeout), bounded_timeout)
            self.port.timeout = bounded_timeout
            try:
                while len(response) < expected_bytes and time.monotonic() < deadline:
                    chunk = self.port.read(expected_bytes - len(response))
                    if chunk:
                        response.extend(chunk)
            finally:
                self.port.timeout = previous_timeout
            if len(response) != expected_bytes:
                raise TimeoutError(
                    f"Respuesta binaria incompleta del LSV: {len(response)}/{expected_bytes} bytes"
                )
            return bytes(response)

    def start_laser_stream(self, command):
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        with self.lock:
            self.port.reset_input_buffer()
            self.port.write((command + "\r").encode("ascii"))
            self.port.flush()

    def stop_laser_stream(self):
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        self.request_stop_laser_stream()
        self.finish_stop_laser_stream()

    def request_stop_laser_stream(self):
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        with self.lock:
            self.port.write(b"SA:STOP\r")
            self.port.flush()

    def finish_stop_laser_stream(self):
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        time.sleep(0.05)
        with self.lock:
            self.port.reset_input_buffer()

    def read_laser_stream_raw(self, expected_bytes, timeout=1.0):
        if not self.connected:
            raise RuntimeError("El lector RS-232 no está conectado")
        expected_bytes = int(expected_bytes)
        with self.lock:
            deadline = time.monotonic() + float(timeout)
            response = bytearray()
            while len(response) < expected_bytes and time.monotonic() < deadline:
                chunk = self.port.read(expected_bytes - len(response))
                if chunk:
                    response.extend(chunk)
            if len(response) != expected_bytes:
                raise TimeoutError(
                    f"Muestra binaria incompleta del LSV: {len(response)}/{expected_bytes} bytes"
                )
            return bytes(response)

    def close(self):
        with self.lock:
            if self.port is not None:
                try:
                    self.port.close()
                finally:
                    self.port = None
