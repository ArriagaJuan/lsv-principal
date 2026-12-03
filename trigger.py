"""Control serial del trigger: TTL V1 y detección segura de Kistler V2.

Protocolo real de trigger_ttl_controller.ino: 9600 8N1, LF,
PING -> PONG; STATUS -> STATUS,D12=...; PULSE,d12,d10,buzzer,beep -> OK,PULSE;
PULSE_TWICE,width,gap,buzzer,beep -> OK,PULSE_TWICE;
PULSE_TWICE_MASK,mask,width,gap,buzzer,beep -> OK,PULSE_TWICE_MASK;
PULSE_MASK_AUX,mask,pin,width,buzzer,beep -> OK,PULSE_MASK_AUX;
PULSE_TWICE_MASK_AUX,mask,pin,width,gap,buzzer,beep -> OK,PULSE_TWICE_MASK_AUX;
PULSE_HOLD,width,buzzer,beep -> OK,PULSE_HOLD;
En PULSE_TWICE, gap admite hasta 600 s; las salidas permanecen LOW durante ese intervalo.
RESET -> OK,RESET. La respuesta OK,PULSE solo confirma la recepción de la
orden, NO la hora del flanco ni la precisión temporal del pulso.

Kistler V2 se identifica por PONG,KISTLER_TRIGGER_V2 y se consulta con STATUS.
Como su protocolo de salidas no está documentado/verificado, este módulo lo
mantiene en modo de solo lectura: no envía PULSE, OUT ni RESET.
"""
from __future__ import annotations
import re
import threading
import time
from serial_device import SerialDevice

MAX_DURATION_US = 1_000_000  # límite conservador de PULSE y del buzzer
MAX_HOLD_DURATION_US = 600_000_000  # hasta 600 s
MAX_PULSE_INTERVAL_US = 600_000_000  # máximo 600 s entre los dos pulsos
_STATUS = re.compile(r"^STATUS,D12=[01],D10=[01],BUZZER=[01],P12_ACTIVE=[01],P10_ACTIVE=[01]$")
_STATUS_V2 = re.compile(r"^STATUS,EXT=D\d+=[01],LASER=D\d+=[01],STATE=[A-Z0-9_]+$")
_V2_PING = "PONG,KISTLER_TRIGGER_V2"


class TriggerController:
    def __init__(self, device=None):
        self.device = device if device is not None else SerialDevice()
        self.mode = None
        self.lock = threading.RLock()
        self.last_command_monotonic_ns = None
        self.last_ack_monotonic_ns = None
        self.last_command = ""
        self.last_status = None

    @property
    def connected(self):
        return bool(self.device.connected) and self.mode in ("v1", "kistler_v2")

    def _query(self, command, expected, seconds=1.5):
        """Un envío de comandos físicos, SIN reintentos automáticos.

        Respuestas READY o DONE rezagadas son informativas; error ERR falla.
        """
        with self.lock:
            if not self.device.connected:
                raise RuntimeError("Puerto del Arduino desconectado")
            raw = (command + "\n").encode("ascii")
            port = self.device.port
            port.reset_input_buffer()
            self.last_command = command
            self.last_command_monotonic_ns = time.monotonic_ns()
            self.last_ack_monotonic_ns = None
            self.device.write(raw)
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                reply = port.readline().decode("ascii", errors="replace").strip()
                if not reply:
                    continue
                if reply.startswith("ERR,"):
                    raise RuntimeError(f"Arduino rechazó {command.split(',')[0]}: {reply}")
                if expected(reply):
                    self.last_ack_monotonic_ns = time.monotonic_ns()
                    return reply
            raise TimeoutError(f"Arduino no confirmó {command.split(',')[0]} en {seconds} s; "
                               "NO se reintentó automáticamente para evitar doble disparo")

    def connect(self, port):
        with self.lock:
            self.close()
            self.device.open(port, 9600)
            try:
                # Arduino Uno suele resetearse al abrir el puerto. PING es seguro reintentar.
                deadline = time.monotonic() + 4.5
                ping_response = None
                while time.monotonic() < deadline:
                    try:
                        ping_response = self._query(
                            "PING", lambda response: response in ("PONG", _V2_PING), seconds=0.35
                        )
                        break
                    except TimeoutError:
                        time.sleep(0.1)
                    except RuntimeError as exc:
                        # Algunos firmwares emiten ERR,UNKNOWN_CMD durante el reinicio USB/serial.
                        if 'ERR,UNKNOWN_CMD' not in str(exc):
                            raise
                        time.sleep(0.1)
                else:
                    raise RuntimeError("No se detectó el firmware TTL V1 (respuesta PONG a 9600 baud)")
                self.mode = "v1" if ping_response == "PONG" else "kistler_v2"
                state = self.status()
                if self.mode == "v1":
                    if not _STATUS.fullmatch(state):
                        raise RuntimeError(f"La respuesta STATUS no coincide con el TTL V1: {state!r}")
                    # El protocolo V1 documenta RESET como estado seguro en conexión.
                    self.stop()
                    return f"Arduino UNO TTL V1 · 9600 baud · {port} · D12/D10"
                if not _STATUS_V2.fullmatch(state):
                    raise RuntimeError(f"La respuesta STATUS no coincide con Kistler V2: {state!r}")
                return f"Kistler Trigger V2 detectado · {port} · consulta de estado solamente"
            except Exception:
                self.mode = None
                self.device.close()
                raise

    def status(self):
        if not self.connected:
            raise RuntimeError("Trigger no conectado o firmware no reconocido")
        pattern = _STATUS if self.mode == "v1" else _STATUS_V2
        self.last_status = self._query("STATUS", lambda s: bool(pattern.fullmatch(s)))
        return self.last_status

    @staticmethod
    def _duration(us, label, maximum_us=MAX_DURATION_US):
        if isinstance(us, bool):
            raise ValueError(f"{label}: duración inválida")
        if isinstance(us, float) and not us.is_integer():
            raise ValueError(f"{label}: especifica microsegundos enteros")
        try:
            value = int(us)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"{label}: duración inválida") from exc
        if not 0 <= value <= maximum_us:
            raise ValueError(f"{label}: duración debe ser entre 0 y {maximum_us} µs")
        return value

    def _require_ttl_v1(self):
        if not self.connected:
            raise RuntimeError("Arduino no conectado o no reconocido")
        if self.mode != "v1":
            raise RuntimeError(
                "Kistler Trigger V2 detectado: por ahora solo se admite consulta de estado; "
                "no se envió ningún comando de salida."
            )

    def set_output(self, pin, state):
        """Fija D10/D12 en HIGH/LOW usando el comando OUT del firmware TTL V1."""
        self._require_ttl_v1()
        if isinstance(pin, bool):
            raise ValueError('Pin inválido: solo se admite D10 o D12')
        if isinstance(pin, float) and not pin.is_integer():
            raise ValueError('Pin inválido: solo se admite D10 o D12')
        try:
            pin = int(pin)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError('Pin inválido: solo se admite D10 o D12') from exc
        if pin not in (10, 12):
            raise ValueError('Pin inválido: solo se admite D10 o D12')
        if state not in (False, True, 0, 1):
            raise ValueError('Estado inválido: usa HIGH/1 o LOW/0')
        return self._query(
            f'OUT,{pin},{int(bool(state))}', lambda reply: reply == 'OK,OUT', seconds=2
        )

    @staticmethod
    def _aux_pin(pin):
        if isinstance(pin, bool) or (isinstance(pin, float) and not pin.is_integer()):
            raise ValueError('Salida auxiliar inválida: elige D2-D9, excepto D10/D12')
        try:
            value = int(pin)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError('Salida auxiliar inválida: elige D2-D9, excepto D10/D12') from exc
        if value not in (2, 3, 4, 5, 6, 7, 8, 9):
            raise ValueError('Salida auxiliar inválida: elige D2-D9, excepto D10/D12')
        return value

    def set_aux_output(self, pin, state):
        """Fija una salida auxiliar D2-D9 del Arduino Uno en HIGH o LOW."""
        self._require_ttl_v1()
        pin = self._aux_pin(pin)
        if state not in (False, True, 0, 1):
            raise ValueError('Estado inválido: usa HIGH/1 o LOW/0')
        return self._query(
            f'AUX_OUT,{pin},{int(bool(state))}',
            lambda reply: reply == 'OK,AUX_OUT', seconds=2,
        )

    def pulse_aux_output(self, pin, duration_us):
        """Emite un pulso temporizado en una salida auxiliar D2-D9."""
        self._require_ttl_v1()
        pin = self._aux_pin(pin)
        duration = self._duration(duration_us, 'Pulso auxiliar', MAX_HOLD_DURATION_US)
        if duration == 0:
            raise ValueError('La duración del pulso auxiliar debe ser mayor que cero')
        return self._query(
            f'AUX_PULSE,{pin},{duration}',
            lambda reply: reply == 'OK,AUX_PULSE', seconds=2,
        )

    def beep(self, duration_us):
        """Activa el buzzer D13 por la duración solicitada en microsegundos."""
        self._require_ttl_v1()
        duration = self._duration(duration_us, 'Buzzer')
        if duration == 0:
            raise ValueError('La duración del buzzer debe ser mayor que cero')
        return self._query(
            f'BEEP,{duration}', lambda reply: reply == 'OK,BEEP', seconds=2
        )

    def start(self, duration_us_12=0, duration_us_10=0, *,
              buzzer_on_complete=False, buzzer_duration_us=5000,
              pulse_mode='simultaneous', delay_us=0,
              aux_pin=None, aux_duration_us=0):
        self._require_ttl_v1()
        pulse_max_us = (
            MAX_HOLD_DURATION_US if pulse_mode in ('two_pulses', 'hold')
            else MAX_DURATION_US
        )
        d12 = self._duration(duration_us_12, "D12", pulse_max_us)
        d10 = self._duration(duration_us_10, "D10", pulse_max_us)
        aux_duration = self._duration(aux_duration_us, 'Salida auxiliar', pulse_max_us)
        if aux_pin is not None and (not isinstance(aux_pin, int) or not 2 <= aux_pin <= 9):
            raise ValueError('La salida auxiliar debe ser un pin configurable D2-D9.')
        if (aux_pin is None) != (aux_duration == 0):
            raise ValueError('La salida auxiliar y su duración deben configurarse juntas.')
        if not (d12 or d10 or aux_pin is not None):
            raise ValueError("Configura al menos un canal del trigger con duración distinta de 0")
        if aux_pin is not None and aux_duration == 0:
            raise ValueError('La duración de la salida auxiliar debe ser mayor que cero.')
        buzzer_us = self._duration(buzzer_duration_us, 'Buzzer')
        if pulse_mode == 'simultaneous':
            if aux_pin is not None:
                widths = [value for value in (d12, d10, aux_duration) if value]
                if len(set(widths)) != 1:
                    raise ValueError('Las salidas seleccionadas deben tener la misma duración.')
                mask = (1 if d12 else 0) | (2 if d10 else 0)
                command = (
                    f'PULSE_MASK_AUX,{mask},{aux_pin},{aux_duration},'
                    f'{int(bool(buzzer_on_complete))},{buzzer_us}'
                )
                expected = lambda reply: reply == 'OK,PULSE_MASK_AUX'
            else:
                command = f"PULSE,{d12},{d10},{int(bool(buzzer_on_complete))},{buzzer_us}"
                expected = lambda reply: reply == 'OK,PULSE'
        elif pulse_mode == 'two_pulses':
            widths = [value for value in (d12, d10, aux_duration) if value]
            if len(set(widths)) > 1:
                raise ValueError('Ambas salidas deben tener la misma duración.')
            width = max(widths, default=0)
            if width == 0:
                raise ValueError('Selecciona al menos una salida con duración mayor que cero.')
            interval = self._duration(
                delay_us, 'Intervalo entre pulsos', MAX_PULSE_INTERVAL_US
            )
            if interval == 0:
                raise ValueError('El intervalo entre pulsos debe ser mayor que 0 µs.')
            if aux_pin is not None:
                mask = (1 if d12 else 0) | (2 if d10 else 0)
                command = (
                    f'PULSE_TWICE_MASK_AUX,{mask},{aux_pin},{width},{interval},'
                    f'{int(bool(buzzer_on_complete))},{buzzer_us}'
                )
                expected = lambda reply: reply == 'OK,PULSE_TWICE_MASK_AUX'
            elif d12 and d10:
                command = (
                    f'PULSE_TWICE,{width},{interval},'
                    f'{int(bool(buzzer_on_complete))},{buzzer_us}'
                )
                expected = lambda reply: reply == 'OK,PULSE_TWICE'
            else:
                mask = 1 if d12 else 2
                command = (
                    f'PULSE_TWICE_MASK,{mask},{width},{interval},'
                    f'{int(bool(buzzer_on_complete))},{buzzer_us}'
                )
                expected = lambda reply: reply == 'OK,PULSE_TWICE_MASK'
        elif pulse_mode == 'hold':
            widths = [value for value in (d12, d10, aux_duration) if value]
            if len(set(widths)) > 1:
                raise ValueError('Ambas salidas deben tener la misma duración.')
            width = max(widths, default=0)
            if width == 0:
                raise ValueError('Selecciona al menos una salida con duración mayor que cero.')
            if aux_pin is not None:
                mask = (1 if d12 else 0) | (2 if d10 else 0)
                command = (
                    f'PULSE_MASK_AUX,{mask},{aux_pin},{width},'
                    f'{int(bool(buzzer_on_complete))},{buzzer_us}'
                )
                expected = lambda reply: reply == 'OK,PULSE_MASK_AUX'
            elif d12 and d10:
                command = f'PULSE_HOLD,{width},{int(bool(buzzer_on_complete))},{buzzer_us}'
                expected = lambda reply: reply == 'OK,PULSE_HOLD'
            else:
                command = f'PULSE,{d12},{d10},{int(bool(buzzer_on_complete))},{buzzer_us}'
                expected = lambda reply: reply == 'OK,PULSE'
        else:
            raise ValueError(f'Modo de pulso no admitido: {pulse_mode!r}')
        try:
            return self._query(command, expected, seconds=2)
        except RuntimeError as exc:
            if 'ERR,UNKNOWN_CMD' in str(exc):
                raise RuntimeError(
                    'El firmware del Arduino no admite el modo de pulso seleccionado. '
                    'Actualiza el firmware TTL V1 desde la carpeta arduino.'
                ) from exc
            raise

    # Alias compatibles con el módulo del 21 de octubre.
    def request_start(self, duration_us_12=0, duration_us_10=0):
        return self.start(duration_us_12, duration_us_10)

    def wait_start_confirmation(self, seconds=2):
        # La confirmación se verifica sincrónicamente dentro de request_start.
        if self.last_ack_monotonic_ns is None:
            return None
        if self.last_command.startswith('PULSE_TWICE_MASK,'):
            return 'OK,PULSE_TWICE_MASK'
        if self.last_command.startswith('PULSE_TWICE_MASK_AUX,'):
            return 'OK,PULSE_TWICE_MASK_AUX'
        if self.last_command.startswith('PULSE_MASK_AUX,'):
            return 'OK,PULSE_MASK_AUX'
        if self.last_command.startswith('PULSE_TWICE,'):
            return 'OK,PULSE_TWICE'
        if self.last_command.startswith('PULSE_HOLD,'):
            return 'OK,PULSE_HOLD'
        return 'OK,PULSE' if self.last_command.startswith('PULSE,') else None

    def stop(self):
        if not self.device.connected:
            return None
        if self.mode == "kistler_v2":
            return None
        return self._query("RESET", lambda s: s == "OK,RESET", seconds=2)

    def request_stop(self):
        return self.stop()

    def wait_stop_confirmation(self, seconds=2):
        return "OK,RESET" if self.last_ack_monotonic_ns is not None and self.last_command == "RESET" else None

    def close(self):
        with self.lock:
            if self.device.connected:
                try:
                    self.stop()
                except Exception:
                    pass  # cerrar puerto incluso si la conexión falla; verificar LOW físicamente
            self.mode = None
            self.device.close()
