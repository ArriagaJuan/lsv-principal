"""Conector genérico para el LSV. TCP es una aproximación no vista completa en video."""
import socket
import errno
import math
import struct
import threading
import time
from serial_device import SerialDevice
from config import LASER_RESPONSE_DELAY_SECONDS

class LSVConnection:
    def __init__(self):
        self.serial = SerialDevice()
        self.tcp = None
        self.control_tcp = None
        self._tcp_endpoint = None
        self.lock = threading.RLock()
        self.transport = None
        self.velocity_base_unit = 0  # 0=ISO m/min; 1=US ft/min, per UNIT?BASE.
        self._stream_active = False
        self._stream_stop_requested = False
        self.last_status_byte = None
        self.last_length_active = False
        self.last_length_complete = False

    def _require_command_channel(self):
        if self._stream_active:
            raise RuntimeError(
                'No se pueden consultar ajustes durante el flujo binario de muestras; '
                'detén primero el flujo SA.'
            )

    @property
    def connected(self):
        return self.serial.connected if self.transport == "RS232" else self.tcp is not None

    def open_serial(self, port, baudrate=9600):
        self.close()
        self.serial.open(port, baudrate=baudrate)
        self.transport = "RS232"

    def open_tcp(self, host, port, timeout=2):
        self.close()
        self.tcp = socket.create_connection((host, int(port)), timeout=timeout)
        self.tcp.settimeout(0.3)
        self._tcp_endpoint = (host, int(port), timeout)
        self.transport = "TCP"

    def _remote_control_socket(self):
        if self.transport != 'TCP':
            return None
        if self.control_tcp is None:
            if self._tcp_endpoint is None:
                # Compatibility for in-memory test sockets and injected transports.
                return self.tcp
            host, port, timeout = self._tcp_endpoint
            self.control_tcp = socket.create_connection((host, port), timeout=timeout)
            self.control_tcp.settimeout(0.3)
        return self.control_tcp

    def write(self, data):
        if not self.connected:
            raise RuntimeError("LSV sin conexión")
        data = data.encode("ascii") if isinstance(data, str) else data
        with self.lock:
            self._require_command_channel()
            if self.transport == "RS232":
                self.serial.write(data)
            else:
                self.tcp.sendall(data)

    def query_laser(self, command):
        if not self.connected:
            raise RuntimeError("LSV sin conexión")
        with self.lock:
            self._require_command_channel()
            if self.transport == "RS232":
                return self.serial.query_laser(command)
            try:
                return self._query_tcp_text(command)
            except OSError as exc:
                lost = (isinstance(exc, ConnectionError)
                        or exc.errno == errno.ENOTCONN
                        or getattr(exc, 'winerror', None) in (10054, 10057))
                if command != 'LEN?TRIGSRC' or not lost or self._tcp_endpoint is None:
                    raise
                host, port, timeout = self._tcp_endpoint
                try:
                    self.open_tcp(host, port, timeout)
                    return self._query_tcp_text(command)
                except OSError:
                    self.close()
                    raise

    def _query_tcp_text(self, command):
        self.tcp.sendall((command + "\r").encode("ascii"))
        response = bytearray()
        deadline = time.monotonic() + 1.0
        last_byte = None
        while time.monotonic() < deadline:
            try:
                part = self.tcp.recv(4096)
                if not part:
                    raise ConnectionError("Conexión TCP cerrada")
                response.extend(part)
                last_byte = time.monotonic()
            except socket.timeout:
                if response and last_byte and time.monotonic() - last_byte > LASER_RESPONSE_DELAY_SECONDS:
                    break
        return response.decode("ascii", errors="replace").strip()

    def query_velocity(self):
        """Lee una muestra según el protocolo documentado del ProSpeed LSV-2100 G2."""
        packet = self._query_binary('GET?VELO', 5)
        status = packet[0]
        self._validate_status(status)
        velocity = struct.unpack('>f', packet[1:5])[0]
        if not math.isfinite(velocity):
            raise ValueError(f"El LSV devolvió velocidad no finita: {velocity!r}")
        return velocity * 0.3048 if self.velocity_base_unit == 1 else velocity

    def query_measurement(self, timeout=1.0):
        """Lee VELO y CURRLEN actuales que entrega el LSV, sin integrar velocidad aquí."""
        packet = self._query_binary('GET?VELO,CURRLEN', 9, timeout=timeout)
        return self._decode_measurement_packet(packet)

    def query_completed_measurement(self):
        """Lee VELO y LEN completado; usar después de detener la medición remota."""
        packet = self._query_binary('GET?VELO,LEN', 9)
        velocity, length = self._decode_measurement_packet(packet)
        status = packet[0]
        return {
            'velocity_m_min': velocity,
            'distance_m': length,
            'status_byte': status,
            'completion_event_flag': bool(status & 0x08),
            'length_active': bool(status & 0x04),
        }

    def start_sample_stream(self, frequency_hz):
        """Inicia el flujo binario Polytec SA a una frecuencia efectiva cercana a la pedida."""
        frequency_hz = float(frequency_hz)
        if not 4 <= frequency_hz <= 1024:
            raise ValueError('El flujo SA admite frecuencias efectivas de 4 a 1024 Hz.')
        divisor = max(1, min(255, round(1024 / frequency_hz)))
        effective_hz = 1024 / divisor
        command = f'SA:VELO,CURRLEN,FREQ={divisor}'
        with self.lock:
            self._require_command_channel()
            if self.transport == 'RS232':
                self.serial.start_laser_stream(command)
            elif self.transport == 'TCP' and self.tcp is not None:
                self.tcp.sendall((command + '\r').encode('ascii'))
            else:
                raise RuntimeError('LSV sin conexión')
            self._stream_active = True
            self._stream_stop_requested = False
        return {'requested_hz': frequency_hz, 'effective_hz': effective_hz,
                'divisor': divisor, 'command': command}

    def read_stream_measurement(self, timeout=1.0):
        """Lee el siguiente paquete de velocidad y longitud del flujo SA."""
        if not self.connected:
            raise RuntimeError('LSV sin conexión')
        with self.lock:
            if not self._stream_active:
                raise RuntimeError('El flujo binario SA del LSV no está iniciado.')
            if self.transport == 'RS232':
                packet = self.serial.read_laser_stream_raw(9, timeout)
            else:
                packet = self._read_tcp_exact(9, timeout)
            return self._decode_measurement_packet(packet)

    def request_sample_stream_stop(self):
        """Envía SA:STOP sin esperar a que termine de vaciarse el flujo binario."""
        if not self.connected:
            raise RuntimeError('LSV sin conexión')
        with self.lock:
            if not self._stream_active or self._stream_stop_requested:
                return
            if self.transport == 'RS232':
                self.serial.request_stop_laser_stream()
            elif self.transport == 'TCP' and self.tcp is not None:
                self.tcp.sendall(b'SA:STOP\r')
            else:
                raise RuntimeError('LSV sin conexión')
            self._stream_stop_requested = True

    def finish_sample_stream_stop(self):
        """Vacía las muestras SA pendientes después de enviar SA:STOP."""
        with self.lock:
            if not self._stream_active:
                return
            if not self._stream_stop_requested:
                self.request_sample_stream_stop()
            if self.transport == 'RS232':
                self.serial.finish_stop_laser_stream()
            elif self.transport == 'TCP' and self.tcp is not None:
                previous_timeout = self.tcp.gettimeout()
                self.tcp.settimeout(0.05)
                deadline = time.monotonic() + 1.0
                last_data = time.monotonic()
                try:
                    while time.monotonic() < deadline:
                        try:
                            if not self.tcp.recv(4096):
                                raise ConnectionError(
                                    'Conexión TCP cerrada al detener el flujo del LSV'
                                )
                        except socket.timeout:
                            if time.monotonic() - last_data >= 0.35:
                                break
                        else:
                            last_data = time.monotonic()
                finally:
                    self.tcp.settimeout(previous_timeout)
            else:
                raise RuntimeError('LSV sin conexión')
            self._stream_active = False
            self._stream_stop_requested = False

    def stop_sample_stream(self):
        """Detiene el flujo SA y espera a vaciar las muestras pendientes."""
        self.request_sample_stream_stop()
        self.finish_sample_stream_stop()

    def start_remote_length(self):
        """Envía el inicio remoto; el LSV no responde con acuse textual."""
        if not self.connected:
            raise RuntimeError('LSV sin conexión')
        with self.lock:
            command = b'REMTRIG:Start\r'
            if self.transport == 'RS232':
                self._require_command_channel()
                self.serial.write(command)
            elif self.transport == 'TCP' and self.tcp is not None:
                self._remote_control_socket().sendall(command)
            else:
                raise RuntimeError('LSV sin conexión')
        return {'sent': True, 'acknowledged': False, 'response': None}

    def stop_remote_length(self):
        """Envía el paro sin esperar texto ni consumir bytes del flujo SA."""
        if not self.connected:
            raise RuntimeError('LSV sin conexión')
        with self.lock:
            stream_active = self._stream_active
            command = b'REMTRIG:Stop\r'
            if self.transport == 'RS232':
                self.serial.write(command)
            elif self.transport == 'TCP' and self.tcp is not None:
                self._remote_control_socket().sendall(command)
            else:
                raise RuntimeError('LSV sin conexión')
            return {
                'sent': True, 'acknowledged': False, 'response': None,
                'stream_active': stream_active,
            }

    def wait_for_remote_length_active(self, timeout=1.0, poll_interval=0.02):
        """Confirma con CURRLEN que REMTRIG:Start ya inició la longitud."""
        deadline = time.monotonic() + max(0.01, float(timeout))
        while True:
            if self.transport == 'TCP' and self.control_tcp is not None:
                with self.lock:
                    packet = self._query_binary_on_tcp(
                        self.control_tcp, 'GET?VELO,CURRLEN', 9
                    )
                self._decode_measurement_packet(packet)
            else:
                self.query_measurement()
            if self.last_length_active:
                return {
                    'active': True,
                    'status_byte': self.last_status_byte,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    'El LSV no confirmó la longitud activa después de REMTRIG:Start '
                    f'(STATUS=0x{self.last_status_byte:02X}).'
                )
            time.sleep(min(max(0.0, float(poll_interval)), remaining))

    def _read_tcp_exact(self, expected_bytes, timeout=1.0):
        packet = bytearray()
        deadline = time.monotonic() + float(timeout)
        previous_timeout = self.tcp.gettimeout()
        self.tcp.settimeout(
            min(previous_timeout, timeout) if previous_timeout is not None else timeout
        )
        try:
            while len(packet) < expected_bytes and time.monotonic() < deadline:
                try:
                    chunk = self.tcp.recv(expected_bytes - len(packet))
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError('Conexión TCP cerrada durante el flujo del LSV')
                packet.extend(chunk)
        finally:
            self.tcp.settimeout(previous_timeout)
        if len(packet) != expected_bytes:
            raise TimeoutError(
                f'Muestra binaria incompleta del LSV: {len(packet)}/{expected_bytes} bytes'
            )
        return bytes(packet)

    def _decode_measurement_packet(self, packet):
        self._validate_status(packet[0])
        self.last_status_byte = packet[0]
        self.last_length_complete = bool(packet[0] & 0x08)
        self.last_length_active = bool(packet[0] & 0x04)
        velocity, current_length = struct.unpack('>ff', packet[1:9])
        if not math.isfinite(velocity):
            raise ValueError(f"El LSV devolvió velocidad no finita: {velocity!r}")
        if not math.isfinite(current_length):
            raise ValueError(f"El LSV devolvió longitud no finita: {current_length!r}")
        if self.velocity_base_unit == 1:
            return velocity * 0.3048, current_length * 0.3048
        return velocity, current_length

    def _query_binary(self, command, expected_bytes, timeout=1.0):
        if not self.connected:
            raise RuntimeError("LSV sin conexión")
        if self.transport == "RS232":
            with self.lock:
                self._require_command_channel()
                return self.serial.query_laser_raw(command, expected_bytes, timeout=timeout)
        else:
            with self.lock:
                self._require_command_channel()
                previous_timeout = self.tcp.gettimeout()
                self.tcp.settimeout(
                    min(previous_timeout, timeout) if previous_timeout is not None else timeout
                )
                try:
                    self.tcp.sendall((command + "\r").encode('ascii'))
                    packet = bytearray()
                    deadline = time.monotonic() + float(timeout)
                    while len(packet) < expected_bytes and time.monotonic() < deadline:
                        try:
                            chunk = self.tcp.recv(expected_bytes - len(packet))
                        except socket.timeout:
                            continue
                        if not chunk:
                            raise ConnectionError("Conexión TCP cerrada durante la lectura del LSV")
                        packet.extend(chunk)
                    if len(packet) != expected_bytes:
                        raise TimeoutError(
                            f"Respuesta binaria incompleta del LSV: {len(packet)}/{expected_bytes} bytes"
                        )
                    return bytes(packet)
                finally:
                    self.tcp.settimeout(previous_timeout)

    def _query_binary_on_tcp(self, tcp_socket, command, expected_bytes):
        tcp_socket.sendall((command + '\r').encode('ascii'))
        packet = bytearray()
        deadline = time.monotonic() + 1.0
        while len(packet) < expected_bytes and time.monotonic() < deadline:
            try:
                chunk = tcp_socket.recv(expected_bytes - len(packet))
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError('Conexión TCP cerrada durante lectura binaria del LSV')
            packet.extend(chunk)
        if len(packet) != expected_bytes:
            raise TimeoutError(
                f'Respuesta binaria incompleta del LSV: {len(packet)}/{expected_bytes} bytes'
            )
        return bytes(packet)

    @staticmethod
    def _validate_status(status):
        # Bits 7..5 are reserved. Bits 4..0 carry valid, length-update,
        # length-active, sensor-error and timing-error flags respectively.
        if status & 0xE0:
            raise ValueError(
                f"Respuesta LSV inválida: el estado 0x{status:02X} contiene bits reservados"
            )
        if status & 0x01:
            raise ValueError(f"El LSV indica error de temporización (STATUS=0x{status:02X})")
        if status & 0x02:
            raise ValueError(f"El LSV indica error de estado (STATUS=0x{status:02X})")
        if not status & 0x10:
            raise ValueError(f"El LSV aún no tiene dato válido (STATUS=0x{status:02X})")

    def close(self):
        with self.lock:
            self.serial.close()
            if self.tcp is not None:
                try:
                    self.tcp.close()
                finally:
                    self.tcp = None
            if self.control_tcp is not None:
                try:
                    self.control_tcp.close()
                finally:
                    self.control_tcp = None
            self._tcp_endpoint = None
            self.transport = None
            self._stream_active = False
            self._stream_stop_requested = False
