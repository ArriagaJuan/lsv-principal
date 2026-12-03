"""Interfaz LSV + Trigger (reconstrucción asistida por grabaciones).

El original se ve en VS Code en el video; esta implementación reproduce el flujo
principal y se distingue de una transcripción exacta del programa perdido.
"""
import json
import math
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide6 import QtCore, QtWidgets, QtGui

from acquisition_plan import AcquisitionPlan
from acquisition_stages import AcquisitionStage, StageSequence, counter_speed_m_min
from stage_units import (
    STAGE_UNITS, m_min_to_stage_value, stage_value_to_m_min,
)
from config import LASER_BAUDRATE, MIN_SERIAL_SAMPLE_PERIOD_SECONDS
from config_store import APP_ROOT, ConfigStore
from comparison import ComparisonAverages
from comparison import compare_averages
from calculos import hz_a_velocidad_m_min, rpm_a_velocidad_m_min
from exporter import export_records, named_export_path, prepare_export_directory
from laser_settings import settings_mismatches
from philips_pm6669 import PhilipsPM6669, describe_identity_options
from lsv_connection import LSVConnection
from trigger import TriggerController
from trigger_timing_calibration import calcular_duracion_corregida
from ui_controls import (
    WheelSafeComboBox, WheelSafeDoubleSpinBox, WheelSafeSpinBox,
)


class TrendPlot(QtWidgets.QWidget):
    """Tendencias en vivo para velocidad y distancia acumulada."""
    def __init__(self, parent=None, *, full_history=False):
        super().__init__(parent)
        self.rows = []
        self.dark_mode = False
        self.full_history = bool(full_history)
        self.setMinimumHeight(140)

    def set_rows(self, rows):
        values = list(rows)
        self.rows = values if self.full_history else values[-500:]
        self.update()

    @staticmethod
    def chart_time(row):
        return float(row.get('session_time_s', row.get('time_s', 0.0)))

    @staticmethod
    def measurement_segments(rows):
        """Devuelve tramos separados por etapa/intento para evitar unirlos."""
        segments = []
        previous_key = object()
        for row in rows:
            stage = row.get('stage')
            if stage is not None:
                key = ('stage', row.get('cycle'), stage)
            else:
                key = ('attempt', row.get('cycle'), row.get('attempt'))
            if not segments or key != previous_key:
                segments.append([])
            segments[-1].append(row)
            previous_key = key
        return segments

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        background = '#1c232d' if self.dark_mode else '#ffffff'
        text_color = '#b5c0ce' if self.dark_mode else '#64748b'
        label_color = '#d7e0eb' if self.dark_mode else '#334155'
        grid_color = '#3a4655' if self.dark_mode else '#e2e8f0'
        painter.fillRect(self.rect(), QtGui.QColor(background))
        painter.setPen(QtGui.QColor(text_color))
        painter.drawText(
            14, 20,
            'HISTORIAL COMPLETO · tiempo de sesión' if self.full_history
            else 'TENDENCIA EN VIVO · tiempo de sesión',
        )
        painter.drawText(self.width() - 300, 20, 'Escala independiente por variable')
        rect = self.rect().adjusted(76, 32, -18, -36)
        if len(self.rows) < 2:
            painter.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter,
                             'La gráfica aparecerá cuando lleguen las primeras muestras.')
            return
        times = [self.chart_time(r) for r in self.rows]
        lo_t, hi_t = min(times), max(times)
        if hi_t <= lo_t: hi_t = lo_t + 1
        colors = ([QtGui.QColor('#60a5fa'), QtGui.QColor('#2dd4bf')] if self.dark_mode else
                  [QtGui.QColor('#2563eb'), QtGui.QColor('#0f766e')])
        keys = ['velocity_m_min', 'distance_m']
        labels = ['Velocidad (m/min)', 'Distancia LSV (m)']
        segments = self.measurement_segments(self.rows)
        for idx, key in enumerate(keys):
            vals = [float(r[key]) for r in self.rows]
            lo, hi = min(vals), max(vals)
            if hi <= lo: hi = lo + 1
            top = rect.top() + idx * rect.height() / 2
            band_h = rect.height() / 2 - 8
            range_color = QtGui.QColor(colors[idx])
            range_color.setAlpha(100)
            for rows_in_segment in segments:
                segment_times = [self.chart_time(row) for row in rows_in_segment]
                segment_values = [float(row[key]) for row in rows_in_segment]
                points = []
                if (self.full_history
                        and len(segment_values) > max(2, int(rect.width()) * 2)):
                    # Conserva la envolvente de cada etapa sin conectarla con la siguiente.
                    bucket_count = max(1, min(len(segment_values), int(rect.width())))
                    painter.setPen(QtGui.QPen(range_color, 1))
                    for bucket in range(bucket_count):
                        first = bucket * len(segment_values) // bucket_count
                        end = (bucket + 1) * len(segment_values) // bucket_count
                        if first >= end:
                            continue
                        values_in_bucket = segment_values[first:end]
                        x = rect.left() + (
                            (segment_times[first] - lo_t) / (hi_t - lo_t) * rect.width()
                        )
                        high_y = top + band_h - (
                            (max(values_in_bucket) - lo) / (hi - lo) * band_h
                        )
                        low_y = top + band_h - (
                            (min(values_in_bucket) - lo) / (hi - lo) * band_h
                        )
                        painter.drawLine(QtCore.QPointF(x, high_y), QtCore.QPointF(x, low_y))
                        average = sum(values_in_bucket) / len(values_in_bucket)
                        middle = (first + end - 1) // 2
                        points.append(QtCore.QPointF(
                            rect.left() + (
                                (segment_times[middle] - lo_t) / (hi_t - lo_t) * rect.width()
                            ),
                            top + band_h - (average - lo) / (hi - lo) * band_h,
                        ))
                else:
                    points = [QtCore.QPointF(
                        rect.left() + (t - lo_t) / (hi_t - lo_t) * rect.width(),
                        top + band_h - (v - lo) / (hi - lo) * band_h,
                    ) for t, v in zip(segment_times, segment_values)]
                painter.setPen(QtGui.QPen(colors[idx], 2))
                if len(points) > 1:
                    painter.drawPolyline(QtGui.QPolygonF(points))
                elif points:
                    painter.drawPoint(points[0])
            painter.setPen(QtGui.QColor(label_color))
            painter.drawText(8, int(top + 16), labels[idx])
            painter.drawText(8, int(top + 34), f'{max(vals):.2f}')
            painter.drawText(8, int(top + band_h + 1), f'{lo:.2f}')
            painter.setPen(QtGui.QPen(colors[idx], 2))
            painter.drawLine(rect.right() - 118, int(top + 10), rect.right() - 98, int(top + 10))
            painter.setPen(QtGui.QColor(text_color))
            painter.drawText(rect.right() - 92, int(top + 14), labels[idx])
        painter.setPen(QtGui.QPen(QtGui.QColor(grid_color), 1))
        painter.drawLine(rect.left(), rect.center().y(), rect.right(), rect.center().y())
        painter.drawText(rect.left(), rect.bottom()+25, f'{lo_t:.1f} s')
        painter.drawText(rect.right()-45, rect.bottom()+25, f'{hi_t:.1f} s')


class FullChartDialog(QtWidgets.QDialog):
    """Ventana maximizada que conserva y dibuja el historial completo."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Monitor LSV · gráfica completa')
        self.setMinimumSize(760, 480)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose, True)
        layout = QtWidgets.QVBoxLayout(self)
        header = QtWidgets.QHBoxLayout()
        self.range_label = QtWidgets.QLabel('Historial completo de la medición')
        self.close_button = QtWidgets.QPushButton('Cerrar')
        self.close_button.clicked.connect(self.close)
        header.addWidget(self.range_label)
        header.addStretch(1)
        header.addWidget(self.close_button)
        layout.addLayout(header)
        self.plot = TrendPlot(full_history=True)
        layout.addWidget(self.plot, 1)

    def set_data(self, rows, dark_mode=False):
        self.plot.dark_mode = bool(dark_mode)
        self.plot.set_rows(rows)
        if rows:
            first = TrendPlot.chart_time(rows[0])
            last = TrendPlot.chart_time(rows[-1])
            self.range_label.setText(
                f'Historial completo · {len(rows):,} muestras · sesión {first:.2f}–{last:.2f} s'
            )
        else:
            self.range_label.setText('Historial completo · sin muestras todavía')


def format_remaining_time(seconds):
    """Formato m:ss.d para el contador regresivo visible durante la medición."""
    tenths = math.ceil(max(0.0, float(seconds)) * 10)
    whole_seconds, tenth = divmod(tenths, 10)
    minutes, seconds = divmod(whole_seconds, 60)
    return f'{minutes:02d}:{seconds:02d}.{tenth}'


def parse_lsv_velocity(response):
    """Solo admite líneas numéricas de la respuesta V. No confundir estados con valores."""
    for raw in reversed(str(response).replace(',', '.').splitlines()):
        candidate = raw.strip().lstrip('Vv:= ').strip()
        try:
            value = float(candidate)
        except ValueError:
            continue
        if math.isfinite(value):
            return value
    raise ValueError(f"El lector no devolvió velocidad numérica: {response!r}")


class LsvWorker(QtCore.QThread):
    sample = QtCore.Signal(object)
    counter_sample = QtCore.Signal(object)
    laser_length_event = QtCore.Signal(object)
    measurement_deadline = QtCore.Signal(float)
    stage_progress = QtCore.Signal(object)
    trigger_pulse_acknowledged = QtCore.Signal(object)
    trigger_outputs_reset = QtCore.Signal(object)
    status = QtCore.Signal(str)
    counter_error = QtCore.Signal(str)
    completed = QtCore.Signal(object)
    error = QtCore.Signal(str)

    def __init__(self, laser, trigger, *, duration_s, cycles, pause_s,
                 sample_s, time_offset_s, autosave, trigger_d12_us=0, trigger_d10_us=0,
                 trigger_aux_pin=None, trigger_aux_duration_us=0,
                 trigger_target_duration_s=None,
                 trigger_buzzer_on_complete=False, trigger_buzzer_duration_us=5000,
                 trigger_pulse_mode='hold', trigger_delay_us=0,
                 manual_trigger_pulse=False, trigger_auto_on_measurement_start=False,
                 quantity_limit=None, velocity_factor=1.0, remote_length=False,
                 length_source=None,
                 stream_frequency_hz=None, stages=None, reference_device=None,
                 reference_reader=None, counter_reader=None,
                 counter_to_m_min=None, counter_interval_s=1.2, parent=None):
        super().__init__(parent)
        self.laser = laser
        self.trigger = trigger
        self.duration_s = float(duration_s)
        self.cycles = int(cycles)
        self.pause_s = float(pause_s)
        self.stream_frequency_hz = float(stream_frequency_hz) if stream_frequency_hz else None
        requested_sample_s = float(sample_s)
        self.sample_s = (requested_sample_s if self.stream_frequency_hz
                         else max(0.05, requested_sample_s))
        self.time_offset_s = float(time_offset_s)
        self.trigger_d12_us = int(trigger_d12_us)
        self.trigger_d10_us = int(trigger_d10_us)
        self.trigger_aux_pin = int(trigger_aux_pin) if trigger_aux_pin is not None else None
        self.trigger_aux_duration_us = int(trigger_aux_duration_us)
        if trigger_target_duration_s is None:
            trigger_target_duration_s = max(
                self.trigger_d12_us, self.trigger_d10_us,
                self.trigger_aux_duration_us,
            ) / 1_000_000
        self.trigger_target_duration_s = (
            float(trigger_target_duration_s)
            if trigger_target_duration_s and trigger_target_duration_s > 0 else None
        )
        self.trigger_pulse_mode = str(trigger_pulse_mode)
        self.trigger_delay_us = int(trigger_delay_us)
        self.manual_trigger_pulse = bool(manual_trigger_pulse)
        self.trigger_auto_on_measurement_start = bool(trigger_auto_on_measurement_start)
        self.trigger_buzzer_on_complete = bool(trigger_buzzer_on_complete)
        self.trigger_buzzer_duration_us = int(trigger_buzzer_duration_us)
        self.quantity_limit = int(quantity_limit) if quantity_limit else None
        self.velocity_factor = float(velocity_factor)
        self.remote_length = bool(remote_length)
        self.length_source = length_source
        self.capture_final_length = (
            self.remote_length or self.length_source in (1, 2, 3)
        )
        self.stages = tuple(stages or ())
        self.reference_device = reference_device
        self.reference_reader = reference_reader
        self.counter_reader = counter_reader
        self.counter_to_m_min = counter_to_m_min
        self.counter_interval_s = max(0.1, float(counter_interval_s))
        if (self.stages and self.reference_device == 'philips'
                and callable(self.counter_reader)
                and callable(self.counter_to_m_min)):
            self.reference_reader = self._read_stage_counter_reference
        if self.stages and not callable(self.reference_reader):
            raise ValueError('La adquisición por etapas requiere un lector de referencia.')
        self.autosave = Path(autosave)
        self.cancel = threading.Event()
        self.plan = AcquisitionPlan(
            self.duration_s, self.cycles * max(1, len(self.stages)), self.pause_s
        )
        self.rows = []
        self.final_lengths = []
        self.laser_length_events = []
        self.counter_rows = []
        self._counter_stop = threading.Event()
        self._counter_measurement_active = threading.Event()
        self._counter_read_lock = threading.Lock()
        self._counter_rows_lock = threading.Lock()
        self._active_cycle = None
        self._active_attempt = None
        self._active_stage = None
        self._active_stage_target_m_min = None
        self._active_stage_tolerance_percent = None
        self._active_reference_device = None
        self._journal_lock = threading.Lock()
        self._journal = None
        self._run_started_monotonic = None

    def request_stop(self):
        self.cancel.set()
        self._counter_stop.set()

    @staticmethod
    def _check_lsv_command_reply(command, response):
        reply = str(response or '').strip()
        lowered = reply.casefold()
        if ('unknown command' in lowered or 'invalid command' in lowered
                or lowered.startswith(('error', 'err '))):
            raise RuntimeError(f'{command}: el LSV rechazó la orden ({reply}).')
        return reply

    def _journal_length_event(self, action, *, result, response=None, acknowledged=False):
        journal = self._journal
        if journal is None or journal.closed:
            return
        event = {
            'kind': 'length_control',
            'action': action,
            'time_s': round(time.monotonic() - self._run_started_monotonic, 6),
            'acquired_at': datetime.now().isoformat(timespec='milliseconds'),
            'result': result,
            'acknowledged': bool(acknowledged),
            'response': str(response or ''),
        }
        try:
            with self._journal_lock:
                journal.write(json.dumps(event, ensure_ascii=False) + '\n')
                journal.flush()
        except (OSError, ValueError):
            pass

    def _wait(self, seconds):
        return not self.cancel.wait(max(0.0, seconds))

    def _capture_counter_read(self, context):
        with self._counter_rows_lock:
            stage_context = {
                'cycle': self._active_cycle,
                'attempt': self._active_attempt,
                'stage': self._active_stage,
                'stage_target_m_min': self._active_stage_target_m_min,
                'stage_tolerance_percent': self._active_stage_tolerance_percent,
                'stage_reference_device': self._active_reference_device,
            }
        with self._counter_read_lock:
            reading = dict(self.counter_reader())
        now_monotonic = time.monotonic()
        try:
            equivalent = self.counter_to_m_min(reading) if self.counter_to_m_min else None
        except Exception:
            equivalent = None
        with self._counter_rows_lock:
            row = {
                'sample': len(self.counter_rows) + 1,
                'time_s': round(now_monotonic - self._run_started_monotonic, 6),
                'acquired_at': datetime.now().isoformat(timespec='milliseconds'),
                'function': reading.get('function', ''),
                'value': float(reading['value']),
                'unit': str(reading.get('unit', '')),
                'velocity_m_min': equivalent,
                'context': context,
                'raw': str(reading.get('raw', '')),
                **stage_context,
            }
            self.counter_rows.append(row)
        journal = self._journal
        if journal is not None and not journal.closed:
            try:
                with self._journal_lock:
                    journal.write(json.dumps({'kind': 'counter', **row}, ensure_ascii=False) + '\n')
                    journal.flush()
            except (OSError, ValueError):
                pass
        self.counter_sample.emit(row)
        return reading

    def _read_stage_counter_reference(self):
        reading = self._capture_counter_read('referencia de etapa')
        return float(self.counter_to_m_min(reading))

    def _sample_counter_continuously(self):
        while not self._counter_stop.is_set() and not self.cancel.is_set():
            if not self._counter_measurement_active.wait(0.01):
                continue
            if self._counter_stop.is_set() or self.cancel.is_set():
                return
            try:
                self._capture_counter_read('adquisición')
            except Exception as exc:
                self.counter_error.emit(f'Lectura del PM 6669: {exc}; el LSV continúa.')
                if self._counter_stop.wait(0.5):
                    return
                continue
            if self._counter_stop.wait(self.counter_interval_s):
                return

    def run(self):
        counter_thread = None
        try:
            self.autosave.parent.mkdir(parents=True, exist_ok=True)
            with self.autosave.open('w', encoding='utf-8') as journal:
                self._journal = journal
                self._run_started_monotonic = time.monotonic()
                if self.counter_reader is not None:
                    counter_thread = threading.Thread(
                        target=self._sample_counter_continuously,
                        name='PM6669-acquisition-reader', daemon=True,
                    )
                    counter_thread.start()
                else:
                    counter_thread = None
                work_items = []
                for cycle in range(1, self.cycles + 1):
                    if self.stages:
                        work_items.extend((cycle, number, stage)
                                          for number, stage in enumerate(self.stages, 1))
                    else:
                        work_items.append((cycle, None, None))
                for task_number, (cycle, stage_number, stage) in enumerate(work_items):
                    if self.cancel.is_set():
                        break
                    active_attempt = stage_number if stage is not None else self.plan.current_attempt + 1
                    with self._counter_rows_lock:
                        self._active_cycle = cycle
                        self._active_attempt = active_attempt
                        self._active_stage = stage_number
                        self._active_stage_target_m_min = (
                            stage.target_m_min if stage is not None else None
                        )
                        self._active_stage_tolerance_percent = (
                            stage.tolerance_percent if stage is not None else None
                        )
                        self._active_reference_device = (
                            self.reference_device if stage is not None else None
                        )
                    if (cycle > 1 and task_number > 0
                            and work_items[task_number - 1][0] != cycle
                            and not self.stages and not self._wait(self.pause_s)):
                        break
                    stage_reference_m_min = None
                    if stage is not None:
                        self.status.emit(
                            f'Ciclo {cycle}/{self.cycles} · etapa {stage_number}/{len(self.stages)}: '
                            f'esperando {stage.target_m_min:g} ±{stage.tolerance_percent:g} % m/min '
                            f'en {self.reference_device}, estable durante {self.pause_s:g} s.'
                        )
                        try:
                            def report_stage_progress(reading, in_margin,
                                                      stable_elapsed, stable_remaining):
                                self.stage_progress.emit({
                                    'stage': stage_number,
                                    'stage_count': len(self.stages),
                                    'phase': 'stabilizing' if in_margin else 'waiting',
                                    'in_margin': in_margin,
                                    'reading_m_min': reading,
                                    'target_m_min': stage.target_m_min,
                                    'tolerance_percent': stage.tolerance_percent,
                                    'stable_elapsed_s': stable_elapsed,
                                    'stable_required_s': self.pause_s,
                                    'stable_remaining_s': stable_remaining,
                                })

                            stage_reference_m_min = stage.wait_until_ready(
                                self.reference_reader, self.cancel,
                                on_reading=lambda value: self.status.emit(
                                    f'Etapa {stage_number}: referencia {value:.3f} m/min '
                                    f'(objetivo {stage.target_m_min:.3f} ±{stage.tolerance_percent:g} %).'
                                ),
                                on_progress=report_stage_progress,
                                stable_seconds=self.pause_s,
                            )
                        except InterruptedError:
                            break
                        self.stage_progress.emit({
                            'stage': stage_number,
                            'stage_count': len(self.stages),
                            'phase': 'ready',
                            'in_margin': True,
                            'reading_m_min': stage_reference_m_min,
                            'target_m_min': stage.target_m_min,
                            'tolerance_percent': stage.tolerance_percent,
                            'stable_elapsed_s': self.pause_s,
                            'stable_required_s': self.pause_s,
                            'stable_remaining_s': 0.0,
                        })
                        with self._journal_lock:
                            journal.write(json.dumps({
                                'kind': 'stage_release', 'cycle': cycle,
                                'stage': stage_number,
                                'reference_device': self.reference_device,
                                'target_m_min': stage.target_m_min,
                                'tolerance_percent': stage.tolerance_percent,
                                'stable_seconds': self.pause_s,
                                'reference_m_min': stage_reference_m_min,
                                'released_at': datetime.now().isoformat(timespec='milliseconds'),
                            }, ensure_ascii=False) + '\n')
                            journal.flush()
                        if self.cancel.is_set():
                            break
                    attempt_number = stage_number if stage is not None else self.plan.current_attempt + 1
                    self.plan.start_attempt(cycle=cycle, attempt=attempt_number)
                    if stage is None:
                        self.status.emit(f"Ciclo {cycle}/{self.cycles}: intento {attempt_number} en curso")
                    else:
                        self.status.emit(
                            f'Ciclo {cycle}/{self.cycles} · etapa {stage_number}/{len(self.stages)}: '
                            f'medición {attempt_number} en curso.'
                        )
                    trigger_active = False
                    trigger_ack = None
                    trigger_sent_ns = None
                    trigger_ack_ns = None
                    trigger_output_deadline = None
                    length_active = False
                    stream_active = False
                    attempt_error = None
                    cleanup_errors = []
                    interrupted = False
                    measurement_started = False
                    start = time.monotonic()
                    measurement_start_monotonic = None
                    stream_start_monotonic = None
                    stream_samples_to_discard = 0
                    gate_by_lsv = False
                    stop_monotonic = None
                    stop_wall_time = None
                    length_active_seen = False
                    previous_length_active = None
                    length_was_closed = False
                    length_active_start_monotonic = None
                    length_active_start_sample = None
                    length_sample_index = 0
                    length_pulse_number = 0
                    ttl_pulse_target_s = self.trigger_target_duration_s
                    expected_pulse_count = (
                        2 if self.trigger_pulse_mode == 'two_pulses' else 1
                    )
                    try:
                        if self.remote_length:
                            # Si el comando llega al sensor pero se pierde la respuesta, aún hay que detenerlo.
                            length_active = True
                            start_method = getattr(self.laser, 'start_remote_length', None)
                            if callable(start_method):
                                start_result = start_method()
                                if not start_result.get('sent', True):
                                    raise RuntimeError('No se pudo enviar REMTRIG:Start.')
                                start_reply = start_result.get('response')
                            else:
                                start_reply = self.laser.query_laser('REMTRIG:Start')
                                self._check_lsv_command_reply('REMTRIG:Start', start_reply)
                            self._journal_length_event(
                                'Start',
                                result=('respuesta_recibida' if str(start_reply or '').strip()
                                        else 'enviado_sin_acuse'),
                                response=start_reply,
                                acknowledged=bool(str(start_reply or '').strip()),
                            )
                            if str(start_reply or '').strip():
                                self.status.emit('Medición de longitud del LSV iniciada (Remote).')
                            else:
                                self.status.emit(
                                    'Orden REMTRIG:Start enviada; el LSV no devolvió acuse textual. '
                                    'Se incluirá CURRLEN en las muestras.'
                                )
                            active_waiter = getattr(
                                self.laser, 'wait_for_remote_length_active', None
                            )
                            if callable(active_waiter):
                                active_state = active_waiter()
                                if not active_state.get('active'):
                                    raise RuntimeError(
                                        'El LSV no confirmó el inicio de la longitud remota.'
                                    )
                                measurement_start_monotonic = time.monotonic()
                                self.status.emit(
                                    'Longitud remota confirmada por el LSV.'
                                )
                        # Arma el flujo antes de disparar para evitar esperar el
                        # inicio de SA después de que el Arduino ya activó las salidas.
                        if self.stream_frequency_hz:
                            stream_active = True
                            stream_start_monotonic = time.monotonic()
                            stream = self.laser.start_sample_stream(self.stream_frequency_hz)
                            effective_stream_hz = float(
                                stream.get('effective_hz', self.stream_frequency_hz)
                            )
                            self.status.emit(
                                f"Flujo LSV preparado: {stream['effective_hz']:.3f} Hz "
                                f"(SA divisor {stream['divisor']}); alistando trigger."
                            )
                        should_send_trigger = (
                            self.manual_trigger_pulse or self.trigger_auto_on_measurement_start
                        )
                        if (should_send_trigger and self.trigger.connected
                                and (self.trigger_d12_us or self.trigger_d10_us
                                     or self.trigger_aux_pin is not None)):
                            # El LSV ya está preparado; el OK del Arduino es el origen común del reloj.
                            trigger_active = True
                            trigger_kwargs = dict(
                                buzzer_on_complete=self.trigger_buzzer_on_complete,
                                buzzer_duration_us=self.trigger_buzzer_duration_us,
                                pulse_mode=self.trigger_pulse_mode,
                                delay_us=self.trigger_delay_us,
                            )
                            if self.trigger_aux_pin is not None:
                                trigger_kwargs.update(
                                    aux_pin=self.trigger_aux_pin,
                                    aux_duration_us=self.trigger_aux_duration_us,
                                )
                            trigger_ack = self.trigger.start(
                                self.trigger_d12_us, self.trigger_d10_us,
                                **trigger_kwargs,
                            )
                            trigger_sent_ns = self.trigger.last_command_monotonic_ns
                            trigger_ack_ns = self.trigger.last_ack_monotonic_ns
                            sync_ns = trigger_ack_ns or trigger_sent_ns
                            sync_start = sync_ns / 1_000_000_000 if sync_ns is not None else None
                            sync_uncertainty_s = 0.0
                            if trigger_sent_ns is not None and trigger_ack_ns is not None:
                                # El flanco sucede después de enviar la orden y antes
                                # de recibir OK; el punto medio minimiza el peor error
                                # posible sin una marca de tiempo eléctrica del Arduino.
                                round_trip_ns = max(0, trigger_ack_ns - trigger_sent_ns)
                                sync_start = (
                                    trigger_sent_ns + round_trip_ns // 2
                                ) / 1_000_000_000
                                sync_uncertainty_s = round_trip_ns / 2_000_000_000
                            pulse_width_s = max(
                                self.trigger_d12_us, self.trigger_d10_us,
                                self.trigger_aux_duration_us,
                            ) / 1_000_000
                            pulse_duration_s = pulse_width_s
                            if self.trigger_pulse_mode == 'two_pulses':
                                pulse_duration_s = (
                                    2 * pulse_width_s + self.trigger_delay_us / 1_000_000
                                )
                            trigger_output_deadline = (
                                (trigger_ack_ns or sync_ns) / 1_000_000_000 + pulse_duration_s
                                if sync_ns is not None else None
                            )
                            if sync_start is not None:
                                measurement_start_monotonic = sync_start
                                if (trigger_ack_ns is not None
                                        and stream_start_monotonic is not None
                                        and effective_stream_hz > 0):
                                    ack_monotonic = trigger_ack_ns / 1_000_000_000
                                    stream_age = max(
                                        0.0, ack_monotonic - stream_start_monotonic
                                    )
                                    # Descarta lo que el flujo almacenó antes del ACK;
                                    # redondear hacia arriba evita usar muestras previas.
                                    stream_samples_to_discard = math.ceil(
                                        stream_age * effective_stream_hz
                                    )
                            # Con TTL mantenido durante toda la adquisición, el estado
                            # de longitud de cada paquete identifica los dos extremos.
                            gate_by_lsv = bool(
                                stream_active and self.length_source == 1
                                and self.quantity_limit is None
                                and self.trigger_pulse_mode == 'hold'
                                and abs(pulse_width_s - self.duration_s) < 0.000001
                            )
                            if gate_by_lsv:
                                stream_samples_to_discard = 0
                            self.trigger_pulse_acknowledged.emit({
                                'command_monotonic_ns': trigger_sent_ns,
                                'ack_monotonic_ns': trigger_ack_ns,
                                'estimated_edge_monotonic_ns': int(sync_start * 1_000_000_000)
                                if sync_start is not None else None,
                                'estimated_edge_uncertainty_s': sync_uncertainty_s,
                                'pretrigger_samples_discarded': stream_samples_to_discard,
                                'effective_sample_hz': effective_stream_hz
                                if stream_start_monotonic is not None else None,
                                'programmed_duration_s': pulse_duration_s,
                                'mode': self.trigger_pulse_mode,
                            })
                            self.status.emit(
                                f'Trigger TTL V1 aceptado: {trigger_ack} · '
                                f'{pulse_width_s:g} s por pulso. '
                                f'Inicio estimado ±{sync_uncertainty_s * 1000:.1f} ms; '
                                f'{stream_samples_to_discard} muestras previas descartadas.'
                            )
                            if self.manual_trigger_pulse:
                                with self._journal_lock:
                                    journal.write(json.dumps({
                                        'kind': 'manual_trigger_pulse',
                                        'acquired_at': datetime.now().isoformat(timespec='milliseconds'),
                                        'outputs': [
                                            pin for pin, duration in (
                                                ('D12', self.trigger_d12_us),
                                                ('D10', self.trigger_d10_us),
                                                (f'D{self.trigger_aux_pin}',
                                                 self.trigger_aux_duration_us),
                                            ) if duration
                                        ],
                                        'duration_us': max(
                                            self.trigger_d12_us, self.trigger_d10_us,
                                            self.trigger_aux_duration_us,
                                        ),
                                        'response': trigger_ack,
                                        'measurement_requested': True,
                                    }, ensure_ascii=False) + '\n')
                                    journal.flush()
                        start = measurement_start_monotonic or time.monotonic()
                        measurement_started = True
                        self._counter_measurement_active.set()
                        deadline = start + self.duration_s
                        self.measurement_deadline.emit(deadline)
                        tick = 0
                        # Margen solo para recibir paquetes ya generados por el LSV.
                        read_deadline = deadline + (max(1.0, 3 / effective_stream_hz)
                                                    if gate_by_lsv else 0.0)
                        while not self.cancel.is_set():
                            if self.quantity_limit and tick >= self.quantity_limit:
                                break
                            remaining = read_deadline - time.monotonic()
                            if remaining <= 0:
                                if gate_by_lsv:
                                    raise RuntimeError('El flujo LSV no confirmó ambos extremos del pulso externo.')
                                break
                            read_timeout = min(1.0, remaining)
                            try:
                                if self.stream_frequency_hz:
                                    velocity, distance = self.laser.read_stream_measurement(
                                        timeout=read_timeout
                                    )
                                else:
                                    velocity, distance = self.laser.query_measurement(
                                        timeout=read_timeout
                                    )
                            except TimeoutError:
                                # La última lectura puede agotarse justo al llegar al
                                # límite. Eso es una parada normal, no un fallo de equipo.
                                if not gate_by_lsv and time.monotonic() + 0.005 >= deadline:
                                    break
                                raise
                            sample_monotonic = time.monotonic()
                            if self.stream_frequency_hz and stream_samples_to_discard:
                                stream_samples_to_discard -= 1
                                continue
                            sample_length_active = getattr(
                                self.laser, 'last_length_active', None
                            )
                            if sample_length_active is not None:
                                sample_length_active = bool(sample_length_active)
                                current_sample_index = length_sample_index
                                length_sample_index += 1
                                event = None
                                if sample_length_active and previous_length_active is not True:
                                    if length_was_closed:
                                        event = {
                                            'state': 'reactivated',
                                            'pulse_number': length_pulse_number + 1,
                                            'expected_pulse_count': expected_pulse_count,
                                        }
                                        length_was_closed = False
                                    length_active_start_monotonic = sample_monotonic
                                    length_active_start_sample = current_sample_index
                                    length_active_seen = True
                                elif (not sample_length_active and length_active_seen
                                      and previous_length_active is True):
                                    length_pulse_number += 1
                                    if (self.stream_frequency_hz
                                            and length_active_start_sample is not None):
                                        observed_duration_s = (
                                            current_sample_index - length_active_start_sample
                                        ) / effective_stream_hz
                                        duration_basis = 'conteo de muestras del flujo SA del LSV'
                                    elif length_active_start_monotonic is not None:
                                        observed_duration_s = (
                                            sample_monotonic - length_active_start_monotonic
                                        )
                                        duration_basis = 'intervalo de recepción de muestras LSV'
                                    else:
                                        observed_duration_s = None
                                        duration_basis = 'duración no disponible'
                                    event = {
                                        'state': 'closed',
                                        'pulse_number': length_pulse_number,
                                        'expected_pulse_count': expected_pulse_count,
                                        'observed_duration_s': (
                                            round(observed_duration_s, 6)
                                            if observed_duration_s is not None else None
                                        ),
                                        'target_duration_s': ttl_pulse_target_s,
                                        'duration_error_s': (
                                            round(observed_duration_s - ttl_pulse_target_s, 6)
                                            if observed_duration_s is not None
                                            and ttl_pulse_target_s is not None else None
                                        ),
                                        'duration_basis': duration_basis,
                                    }
                                    length_was_closed = True
                                previous_length_active = sample_length_active
                                if event is not None:
                                    event.update(
                                        cycle=cycle,
                                        attempt=attempt_number,
                                        stage=stage_number,
                                        sample_rate_hz=(
                                            effective_stream_hz if self.stream_frequency_hz else None
                                        ),
                                        sample_resolution_ms=(
                                            1000 / effective_stream_hz
                                            if self.stream_frequency_hz and effective_stream_hz > 0
                                            else None
                                        ),
                                    )
                                    self.laser_length_events.append(event)
                                    self.laser_length_event.emit(event)
                                    with self._journal_lock:
                                        journal.write(json.dumps({
                                            'kind': 'lsv_length_state', **event,
                                        }, ensure_ascii=False) + '\n')
                                        journal.flush()
                            elapsed = time.monotonic() - start
                            if gate_by_lsv:
                                inside = self.laser.last_length_active
                                if tick == 0 and not inside:
                                    continue
                                last_gate_sample = not inside
                            elif elapsed >= self.duration_s:
                                # No incluyas una respuesta recibida fuera de la ventana.
                                break
                            if (self.remote_length and tick == 0
                                    and getattr(self.laser, 'last_status_byte', None) is not None
                                    and not getattr(self.laser, 'last_length_active', False)):
                                raise RuntimeError(
                                    'El LSV no marcó la longitud como activa en la primera muestra. '
                                    'Verifica que la fuente esté configurada como Remoto.'
                                )
                            # Marca la muestra al recibir la respuesta, no antes de la espera de I/O.
                            elapsed = time.monotonic() - start
                            sample_elapsed = tick / effective_stream_hz if gate_by_lsv else elapsed
                            raw_velocity = velocity
                            velocity *= self.velocity_factor
                            row = {
                                "cycle": cycle,
                                "attempt": attempt_number,
                                "raw_time_s": round(elapsed, 6),
                                "time_s": round(sample_elapsed + self.time_offset_s, 6),
                                "time_source": "LSV SA sample index" if gate_by_lsv else "host reception",
                                "session_time_s": round(
                                    time.monotonic() - self._run_started_monotonic, 6
                                ),
                                "velocity_m_min": round(velocity, 8),
                                "raw_velocity_m_min": round(raw_velocity, 8),
                                "calibration_factor": self.velocity_factor,
                                "distance_m": round(distance, 8),
                                "distance_source": "LSV CURRLEN",
                                "stage": stage_number,
                                "stage_reference_device": self.reference_device if stage else None,
                                "stage_target_m_min": stage.target_m_min if stage else None,
                                "stage_tolerance_percent": stage.tolerance_percent if stage else None,
                                "stage_reference_m_min": stage_reference_m_min,
                                "trigger_ack": trigger_ack,
                                "trigger_command_monotonic_ns": trigger_sent_ns,
                                "trigger_ack_monotonic_ns": trigger_ack_ns,
                                "trigger_d12_us": self.trigger_d12_us if trigger_ack else 0,
                                "trigger_d10_us": self.trigger_d10_us if trigger_ack else 0,
                                "trigger_aux_pin": self.trigger_aux_pin if trigger_ack else None,
                                "trigger_aux_duration_us": (
                                    self.trigger_aux_duration_us if trigger_ack else 0
                                ),
                                "trigger_pulse_mode": self.trigger_pulse_mode if trigger_ack else None,
                                "trigger_delay_us": self.trigger_delay_us if trigger_ack else 0,
                                "trigger_origin": (
                                    'manual_pulse_button' if self.manual_trigger_pulse
                                    else 'measurement_start' if trigger_ack else None
                                ),
                                "trigger_buzzer_on_complete": self.trigger_buzzer_on_complete,
                                "trigger_buzzer_duration_us": self.trigger_buzzer_duration_us,
                                "acquired_at": datetime.now().isoformat(timespec='milliseconds'),
                            }
                            with self._journal_lock:
                                journal.write(json.dumps(row, ensure_ascii=False) + '\n')
                                journal.flush()
                            self.rows.append(row)
                            self.sample.emit(row)
                            tick += 1
                            if gate_by_lsv and last_gate_sample:
                                break
                            remaining = self.sample_s * tick - (time.monotonic() - start)
                            if not self.stream_frequency_hz and remaining > 0 and not self._wait(remaining):
                                break
                        if self.cancel.is_set():
                            interrupted = True
                    except Exception as exc:
                        attempt_error = str(exc)
                    finally:
                        self._counter_measurement_active.clear()
                        if measurement_started and self.quantity_limit is None:
                            elapsed_at_stop = max(0.0, time.monotonic() - start)
                            timing_error = elapsed_at_stop - self.duration_s
                            if not self.cancel.is_set() and not attempt_error:
                                self.measurement_deadline.emit(0.0)
                            timing_event = {
                                'kind': 'measurement_timing',
                                'cycle': cycle,
                                'attempt': attempt_number,
                                'target_duration_s': self.duration_s,
                                'actual_acquisition_s': round(elapsed_at_stop, 6),
                                'stop_error_s': round(timing_error, 6),
                                'stop_reason': ('error' if attempt_error else
                                                'user' if self.cancel.is_set() else 'time'),
                            }
                            if gate_by_lsv and tick and last_gate_sample and not attempt_error:
                                observed_s = (tick - 1) / effective_stream_hz
                                timing_event.update(lsv_gate_duration_s=observed_s,
                                                    lsv_gate_error_s=observed_s - self.duration_s,
                                                    lsv_sample_period_s=1 / effective_stream_hz)
                                self.status.emit(
                                    f'TTL observado por el LSV: {observed_s:.4f} s '
                                    f'(objetivo {self.duration_s:g} s, diferencia '
                                    f'{observed_s - self.duration_s:+.4f} s).'
                                )
                            with self._journal_lock:
                                journal.write(json.dumps(timing_event, ensure_ascii=False) + '\n')
                                journal.flush()
                            if not self.cancel.is_set() and not attempt_error:
                                self.status.emit(
                                    f"Fin de adquisición: objetivo {self.duration_s:.3f} s, "
                                    f"parada {elapsed_at_stop:.3f} s "
                                    f"(desfase {timing_error:+.3f} s)."
                                )
                        stop_sent = False
                        stop_result = None
                        if stream_active and length_active:
                            # Ordena detener SA primero, pero no espera el vaciado: así el
                            # LSV acepta REMTRIG:Stop y cierra LEN antes de drenar el búfer.
                            request_stream_stop = getattr(
                                self.laser, 'request_sample_stream_stop', None
                            )
                            if callable(request_stream_stop):
                                try:
                                    request_stream_stop()
                                except Exception as exc:
                                    cleanup_errors.append(
                                        f'Error al solicitar SA:STOP: {exc}'
                                    )
                        if length_active:
                            # Detén la integración del LSV en el límite solicitado, antes
                            # de vaciar las muestras pendientes del flujo SA.
                            stop_monotonic = time.monotonic()
                            stop_wall_time = datetime.now().isoformat(
                                timespec='milliseconds'
                            )
                            try:
                                stop_method = getattr(self.laser, 'stop_remote_length', None)
                                if callable(stop_method):
                                    stop_result = stop_method()
                                else:
                                    stop_result = {
                                        'acknowledged': True,
                                        'response': self.laser.query_laser('REMTRIG:Stop'),
                                    }
                                if not stop_result.get('sent', True):
                                    raise RuntimeError('No se pudo enviar REMTRIG:Stop.')
                                stop_sent = True
                                length_active = False
                                stop_reply = str(stop_result.get('response') or '').strip()
                                if stop_reply:
                                    self._check_lsv_command_reply('REMTRIG:Stop', stop_reply)
                                    self._journal_length_event(
                                        'Stop', result='respuesta_recibida', response=stop_reply,
                                        acknowledged=True,
                                    )
                                    self.status.emit(
                                        f'Medición de longitud del LSV detenida ({stop_reply}).'
                                    )
                                else:
                                    self._journal_length_event(
                                        'Stop', result='enviado_sin_acuse',
                                        acknowledged=False,
                                    )
                                    self.status.emit(
                                        'Orden REMTRIG:Stop enviada; el LSV cerrará la longitud '
                                        'antes de vaciar las últimas muestras.'
                                    )
                            except Exception as exc:
                                cleanup_errors.append(
                                    f'Error al enviar REMTRIG:Stop antes de vaciar SA: {exc}'
                                )
                        if stream_active:
                            try:
                                finish_stream_stop = getattr(
                                    self.laser, 'finish_sample_stream_stop', None
                                )
                                if callable(finish_stream_stop):
                                    finish_stream_stop()
                                else:
                                    self.laser.stop_sample_stream()
                                stream_active = False
                                self.status.emit('Flujo binario del LSV detenido.')
                            except Exception as exc:
                                cleanup_errors.append(f'Error al detener el flujo del LSV: {exc}')
                        if length_active and not stream_active:
                            # Si el primer envío falló, reintenta con el canal de comandos
                            # libre; no consultes LEN mientras el LSV siga transmitiendo SA.
                            try:
                                stop_monotonic = time.monotonic()
                                stop_wall_time = datetime.now().isoformat(
                                    timespec='milliseconds'
                                )
                                stop_method = getattr(self.laser, 'stop_remote_length', None)
                                if callable(stop_method):
                                    stop_result = stop_method()
                                else:
                                    stop_result = {
                                        'acknowledged': True,
                                        'response': self.laser.query_laser('REMTRIG:Stop'),
                                    }
                                if not stop_result.get('sent', True):
                                    raise RuntimeError('No se pudo enviar REMTRIG:Stop.')
                                stop_sent = True
                                length_active = False
                                stop_reply = str(stop_result.get('response') or '').strip()
                                if stop_reply:
                                    self._check_lsv_command_reply('REMTRIG:Stop', stop_reply)
                                    self._journal_length_event(
                                        'Stop', result='respuesta_recibida', response=stop_reply,
                                        acknowledged=True,
                                    )
                                    self.status.emit(
                                        f'Medición de longitud del LSV detenida ({stop_reply}).'
                                    )
                                else:
                                    self._journal_length_event(
                                        'Stop', result='enviado_sin_acuse',
                                        acknowledged=False,
                                    )
                                    self.status.emit(
                                        'Orden REMTRIG:Stop enviada; el LSV no devolvió acuse textual.'
                                    )
                            except Exception as exc:
                                cleanup_errors.append(
                                    f'Error al reintentar REMTRIG:Stop tras detener SA: {exc}'
                                )
                        if trigger_active:
                            try:
                                # On successful runs, let the configured TTL sequence finish.
                                # Fin/error remains an immediate safe reset path.
                                while (trigger_output_deadline is not None
                                       and not self.cancel.is_set()
                                       and not attempt_error):
                                    remaining_pulse = trigger_output_deadline - time.monotonic()
                                    if remaining_pulse <= 0:
                                        break
                                    self.status.emit(
                                        'Adquisición LSV cerrada; esperando el fin del TTL '
                                        f'programado ({remaining_pulse:.1f} s) antes de RESET. '
                                        'Pulsa Fin para cancelar y apagar las salidas.'
                                    )
                                    if self.cancel.wait(min(remaining_pulse, 0.05)):
                                        break
                                reset_reply = self.trigger.stop()
                                self.trigger_outputs_reset.emit({'reply': reset_reply})
                            except Exception as exc:
                                self.trigger_outputs_reset.emit({'error': str(exc)})
                                cleanup_errors.append(f"Error al detener el trigger: {exc}")
                        if self.capture_final_length and not stream_active:
                            try:
                                final_reader = getattr(
                                    self.laser, 'query_completed_measurement', None
                                )
                                if not callable(final_reader):
                                    raise RuntimeError(
                                        'El lector LSV no implementa GET?VELO,LEN.'
                                    )
                                final_reading = final_reader()
                                final_read_monotonic = time.monotonic()
                                if (final_reading['completion_event_flag']
                                        and not final_reading['length_active']
                                        and not length_was_closed):
                                    event = {
                                        'state': 'closed_unmeasured',
                                        'cycle': cycle,
                                        'attempt': attempt_number,
                                        'stage': stage_number,
                                        'duration_basis': (
                                            'el flujo no capturó muestras activa e inactiva consecutivas'
                                        ),
                                        'sample_rate_hz': None,
                                        'sample_resolution_ms': None,
                                    }
                                    self.laser_length_events.append(event)
                                    self.laser_length_event.emit(event)
                                    length_was_closed = True
                                    with self._journal_lock:
                                        journal.write(json.dumps({
                                            'kind': 'lsv_length_state', **event,
                                        }, ensure_ascii=False) + '\n')
                                        journal.flush()
                                if (not self.remote_length
                                        and not final_reading['completion_event_flag']
                                        and final_reading['length_active']):
                                    self._journal_length_event(
                                        'LEN', result='longitud_sigue_activa',
                                        response={
                                            'status_byte': final_reading['status_byte'],
                                            'distance_m': final_reading['distance_m'],
                                            'length_active': final_reading['length_active'],
                                            'completion_event_flag': final_reading[
                                                'completion_event_flag'
                                            ],
                                        },
                                        acknowledged=True,
                                    )
                                    self.status.emit(
                                        'El LSV aún indica longitud activa y no confirmó el cierre; '
                                        'se conserva la última CURRLEN recibida.'
                                    )
                                    final_reading = None
                                if final_reading is not None:
                                    final_time = round(
                                        (stop_monotonic or time.monotonic()) - start, 6
                                    )
                                    final_row = {
                                        'cycle': cycle,
                                        'attempt': attempt_number,
                                        'stage': stage_number,
                                        'time_s': final_time,
                                        'raw_time_s': final_time,
                                        'acquired_at': stop_wall_time or datetime.now().isoformat(
                                            timespec='milliseconds'
                                        ),
                                        'read_at': datetime.now().isoformat(
                                            timespec='milliseconds'
                                        ),
                                        'velocity_m_min': round(
                                            final_reading['velocity_m_min'] * self.velocity_factor,
                                            8,
                                        ),
                                        'raw_velocity_m_min': round(
                                            final_reading['velocity_m_min'], 8
                                        ),
                                        'distance_m': round(final_reading['distance_m'], 8),
                                        'distance_source': 'LSV LEN (cierre)',
                                        'status_byte': final_reading['status_byte'],
                                        'completion_event_flag': final_reading[
                                            'completion_event_flag'
                                        ],
                                        'length_active': final_reading['length_active'],
                                    }
                                    self.final_lengths.append(final_row)
                                    final_event = {
                                        'kind': 'length_final', **final_row,
                                    }
                                    with self._journal_lock:
                                        journal.write(json.dumps(
                                            final_event, ensure_ascii=False
                                        ) + '\n')
                                        journal.flush()
                                    self.status.emit(
                                        f"Longitud final del LSV: "
                                        f"{final_row['distance_m']:.4f} m."
                                        + (
                                            ' (cierre confirmado por evento).'
                                            if final_row['completion_event_flag']
                                            else ' (LSV inactivo; sin bandera de evento).'
                                        )
                                    )
                            except Exception as exc:
                                self._journal_length_event(
                                    'LEN', result='error', response=exc,
                                    acknowledged=False,
                                )
                                if self.remote_length:
                                    cleanup_errors.append(
                                        f'No se pudo recuperar LEN final del LSV: {exc}'
                                    )
                                else:
                                    self.status.emit(
                                        f'No se pudo leer LEN final del LSV; '
                                        f'se conserva CURRLEN: {exc}'
                                    )
                    if attempt_error or cleanup_errors:
                        reasons = ([attempt_error] if attempt_error else []) + cleanup_errors
                        reason = '; '.join(reasons)
                        self.plan.fail(reason)
                        self.error.emit(reason)
                        break
                    if interrupted or self.cancel.is_set():
                        self.plan.interrupt('Detenido por usuario')
                        break
                    self.plan.complete_attempt()
                    if stage is None or stage_number == len(self.stages):
                        self.status.emit(f"Ciclo {cycle}/{self.cycles} terminado")
                self._counter_stop.set()
                if counter_thread is not None:
                    if counter_thread.is_alive():
                        self.status.emit(
                            'Muestras LSV completas; esperando que termine la lectura actual del contador Philips…'
                        )
                    counter_thread.join(timeout=7.5)
                    if counter_thread.is_alive():
                        self.counter_error.emit(
                            'El PM 6669 no terminó su lectura pendiente al cerrar la adquisición.'
                        )
                self._journal = None
                with self._journal_lock:
                    journal.write(json.dumps({"kind": "attempts", "attempts": [a.__dict__ for a in self.plan.attempts]}, ensure_ascii=False) + '\n')
                    journal.flush()
        except BaseException as exc:
            self.error.emit(f"Error durante la adquisición: {exc}")
        finally:
            self._counter_stop.set()
            if counter_thread is not None and counter_thread.is_alive():
                counter_thread.join(timeout=7.5)
            self._journal = None
            self.completed.emit({"rows": self.rows, "attempts": self.plan.attempts,
                                 "counter_rows": list(self.counter_rows),
                                 "final_lengths": list(self.final_lengths),
                                 "laser_length_events": list(self.laser_length_events),
                                 "autosave": str(self.autosave), "state": self.plan.state})


class LsvPreviewWorker(QtCore.QThread):
    """Lee velocidad actual en reposo, sin agregarla a la adquisición/exportación."""
    sample = QtCore.Signal(object)

    def __init__(self, laser, parent=None):
        super().__init__(parent)
        self.laser = laser
        self._stop_event = threading.Event()

    def request_stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.is_set():
            if not self.laser.connected:
                self.sample.emit(None)
                return
            try:
                velocity = self.laser.query_velocity()
            except Exception:
                self.sample.emit(None)
            else:
                self.sample.emit(velocity)
            self._stop_event.wait(0.5)


class CalibrationWorker(QtCore.QThread):
    progress = QtCore.Signal(int)
    completed = QtCore.Signal(object)
    error = QtCore.Signal(str)

    def __init__(self, laser, reference, parent=None):
        super().__init__(parent)
        self.laser = laser
        self.reference = float(reference)

    def run(self):
        try:
            values = []
            for index in range(100):
                values.append(self.laser.query_velocity())
                self.progress.emit(index + 1)
            average = sum(values) / len(values)
            if average <= 0:
                raise ValueError('El promedio del LSV debe ser positivo para calcular el factor.')
            self.completed.emit({
                'average': average,
                'reference': self.reference,
                'factor': self.reference / average,
                'difference_percent': (average - self.reference) / self.reference * 100 if self.reference else 0,
            })
        except Exception as exc:
            self.error.emit(str(exc))


class TriggerTimingCalibrationWorker(QtCore.QThread):
    progress = QtCore.Signal(str)
    completed = QtCore.Signal(object)
    error = QtCore.Signal(str)

    def __init__(self, laser, trigger, *, target_s, repetitions, outputs, parent=None):
        super().__init__(parent)
        self.laser = laser
        self.trigger = trigger
        self.target_s = float(target_s)
        self.repetitions = int(repetitions)
        self.outputs = dict(outputs)
        self._cancel = threading.Event()

    def request_cancel(self):
        self._cancel.set()
        try:
            self.trigger.stop()
        except Exception:
            pass

    def _measure_pulse(self, target_s, command_us, index, total):
        if self._cancel.is_set():
            raise InterruptedError('Calibración cancelada por el usuario.')
        self.laser.read_stream_measurement(timeout=1.0)
        if self.laser.last_length_active:
            raise RuntimeError(
                'El LSV ya reporta longitud activa antes de calibrar. '
                'Detén o reinicia la longitud remota y vuelve a intentar.'
            )
        self.trigger.start(
            command_us if self.outputs['d12'] else 0,
            command_us if self.outputs['d10'] else 0,
            pulse_mode='hold',
            aux_pin=self.outputs['aux_pin'],
            aux_duration_us=command_us if self.outputs['aux_pin'] is not None else 0,
        )
        started = time.monotonic()
        deadline = started + command_us / 1_000_000 + 5
        samples = []
        first_active = None
        while time.monotonic() < deadline:
            if self._cancel.is_set():
                raise InterruptedError('Calibración cancelada por el usuario.')
            before = time.monotonic()
            self.laser.read_stream_measurement(timeout=1.0)
            after = time.monotonic()
            active = bool(self.laser.last_length_active)
            samples.append(((before + after) / 2, active))
            if active and first_active is None:
                first_active = len(samples) - 1
            elif not active and first_active is not None:
                last_active = len(samples) - 2
                times = [sample[0] for sample in samples]
                count = len(times)
                mean_index = (count - 1) / 2
                mean_time = sum(times) / count
                denominator = sum((i - mean_index) ** 2 for i in range(count))
                if denominator <= 0:
                    raise RuntimeError('No hubo suficientes muestras para estimar el tiempo.')
                period = sum(
                    (i - mean_index) * (moment - mean_time)
                    for i, moment in enumerate(times)
                ) / denominator
                if period <= 0 or last_active < first_active:
                    raise RuntimeError('El flujo del LSV no permitió medir el pulso.')
                observed_s = (last_active - first_active + 1) * period
                frequency_hz = 1 / period
                error_ms = (observed_s - target_s) * 1000
                self.progress.emit(
                    f'Prueba {index}/{total}: {observed_s:.6f} s observados '
                    f'({error_ms:+.3f} ms).'
                )
                return observed_s, frequency_hz
        raise TimeoutError(
            'El LSV no registró el inicio y el fin del pulso. '
            'Verifica el trigger externo y el flujo de muestras.'
        )

    def run(self):
        stream_started = False
        try:
            source = self.laser.query_laser('LEN?TRIGSRC').strip()
            if source != 'LEN:TRIGSRC=1':
                raise RuntimeError(
                    f'El LSV debe estar en trigger externo (actual: {source or "sin respuesta"}).'
                )
            if not self.trigger.connected or self.trigger.mode != 'v1':
                raise RuntimeError('Se requiere un Arduino TTL V1 conectado.')
            if not any((self.outputs['d12'], self.outputs['d10'],
                        self.outputs['aux_pin'] is not None)):
                raise RuntimeError('Selecciona al menos una salida TTL para calibrar.')

            self.laser.start_sample_stream(256)
            stream_started = True
            target_us = round(self.target_s * 1_000_000)
            commands = [target_us] * self.repetitions
            observations = []
            frequencies = []
            total = self.repetitions + 1
            for index, command_us in enumerate(commands, start=1):
                observed, frequency = self._measure_pulse(
                    self.target_s, command_us, index, total
                )
                observations.append(observed)
                frequencies.append(frequency)

            corrected_us, observed_ratio = calcular_duracion_corregida(
                self.target_s, commands, observations
            )
            self.progress.emit(
                f'Mediana: factor observado {observed_ratio:.9f}; '
                f'ancho corregido {corrected_us / 1_000_000:.6f} s. '
                'Midiendo verificación…'
            )
            verified_s, verified_hz = self._measure_pulse(
                self.target_s, corrected_us, total, total
            )
            tolerance_ms = max(10.0, 2000 / verified_hz)
            error_ms = (verified_s - self.target_s) * 1000
            self.completed.emit({
                'target_s': self.target_s,
                'observations_s': observations,
                'factor_observed': observed_ratio,
                'duration_factor': corrected_us / target_us,
                'corrected_width_us': corrected_us,
                'verified_s': verified_s,
                'verification_error_ms': error_ms,
                'tolerance_ms': tolerance_ms,
                'passed': abs(error_ms) <= tolerance_ms,
                'frequency_hz': verified_hz,
                'outputs': list(
                    (['D12'] if self.outputs['d12'] else [])
                    + (['D10'] if self.outputs['d10'] else [])
                    + ([f"D{self.outputs['aux_pin']}"]
                       if self.outputs['aux_pin'] is not None else [])
                ),
                'repetitions': self.repetitions,
            })
        except InterruptedError as exc:
            self.error.emit(str(exc))
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            try:
                self.trigger.stop()
            except Exception:
                pass
            if stream_started:
                try:
                    self.laser.stop_sample_stream()
                except Exception:
                    pass


class ComparisonWorker(QtCore.QThread):
    progress = QtCore.Signal(str)
    lsv_batch_updated = QtCore.Signal(object)
    counter_average_updated = QtCore.Signal(object)
    completed = QtCore.Signal()
    error = QtCore.Signal(str)

    def __init__(self, laser, counter, *, function, stream_frequency_hz=64.0, parent=None):
        super().__init__(parent)
        self.laser = laser
        self.counter = counter
        self.function = str(function)
        self.stream_frequency_hz = float(stream_frequency_hz)
        self._cancel = threading.Event()
        self._user_stopped = threading.Event()
        self._counter_stop = threading.Event()
        self._averages_lock = threading.RLock()
        self.averages = ComparisonAverages()

    def request_stop(self):
        self._user_stopped.set()
        self._cancel.set()
        self._counter_stop.set()

    def was_cancelled(self):
        return self._user_stopped.is_set()

    def reset_averages(self):
        with self._averages_lock:
            self.averages.reset()

    def _measure_counter_continuously(self):
        while not self._counter_stop.is_set():
            try:
                reading = self.counter.measure_once(function=self.function)
                with self._averages_lock:
                    average = self.averages.add_counter_reading(reading['value'])
                average['unit'] = str(reading['unit'])
                self.counter_average_updated.emit(average)
            except Exception as exc:
                message = f'Lectura del PM 6669: {exc}'
                if 'VI_ERROR_TMO' in str(exc) or 'timeout expired' in str(exc).casefold():
                    self.error.emit(f'{message} · se reintentará; el LSV continúa.')
                    if self._counter_stop.wait(1.0):
                        return
                    continue
                self.error.emit(message)
                self._cancel.set()
                self._counter_stop.set()
                return

    def run(self):
        counter_thread = None
        stream_active = False
        try:
            stream = self.laser.start_sample_stream(self.stream_frequency_hz)
            stream_active = True
            counter_thread = threading.Thread(
                target=self._measure_counter_continuously,
                name='PM6669-comparison-reader',
                daemon=True,
            )
            counter_thread.start()
            self.progress.emit(
                f"Comparación activa: promedio LSV cada {ComparisonAverages.LSV_BATCH_SIZE} muestras "
                f"({stream['effective_hz']:.3f} Hz); promedio continuo PM 6669."
            )
            while not self._cancel.is_set():
                velocity, _distance = self.laser.read_stream_measurement(timeout=1.0)
                with self._averages_lock:
                    batch = self.averages.add_lsv_sample(velocity)
                if batch is not None:
                    self.lsv_batch_updated.emit(batch)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self._cancel.set()
            self._counter_stop.set()
            if counter_thread is not None:
                counter_thread.join(timeout=4.0)
            if stream_active:
                try:
                    self.laser.stop_sample_stream()
                except Exception as exc:
                    self.error.emit(f'Error al detener el flujo LSV: {exc}')
            self.completed.emit()


class ComparisonWindow(QtWidgets.QDialog):
    """Ventana independiente de lectura con dígitos, estado y tamaños predefinidos."""
    SIZE_PRESETS = {
        'Compacto': (720, 420, 22),
        'Mediano': (960, 560, 36),
        'Grande': (1280, 760, 54),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Comparación LSV · Philips PM 6669')
        self.resize(*self.SIZE_PRESETS['Mediano'][:2])
        layout = QtWidgets.QVBoxLayout(self)
        toolbar = QtWidgets.QHBoxLayout()
        toolbar.addWidget(QtWidgets.QLabel('Tamaño de lectura'))
        self.size_selector = WheelSafeComboBox()
        self.size_selector.addItems(self.SIZE_PRESETS)
        self.size_selector.setCurrentText('Mediano')
        self.size_selector.currentTextChanged.connect(self._apply_size)
        toolbar.addWidget(self.size_selector)
        toolbar.addSpacing(18)
        toolbar.addWidget(QtWidgets.QLabel('Unidad del contador'))
        self.counter_display_unit = WheelSafeComboBox()
        self.counter_display_unit.addItem('Hz', 'Hz')
        self.counter_display_unit.addItem('rpm', 'rpm')
        self.counter_display_unit.addItem('m/min', 'm/min')
        toolbar.addWidget(self.counter_display_unit)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)
        self.linear_config = QtWidgets.QGroupBox('Conversión del rodillo para m/min')
        linear_form = QtWidgets.QFormLayout(self.linear_config)
        self.linear_source = WheelSafeComboBox()
        self.linear_source.addItem('Frecuencia · Hz (FREQ A)', 'FREQ A')
        self.linear_source.addItem('Velocidad de giro · rpm (RPM A)', 'RPM A')
        self.roller_diameter_mm = QtWidgets.QLineEdit()
        self.roller_diameter_mm.setPlaceholderText('Diámetro real del rodillo en milímetros')
        self.encoder_marks = QtWidgets.QLineEdit()
        self.encoder_marks.setPlaceholderText('Pulsos por vuelta; solo para Hz')
        linear_form.addRow('Señal del contador', self.linear_source)
        linear_form.addRow('Diámetro del rodillo (mm)', self.roller_diameter_mm)
        linear_form.addRow('Marcas/pulsos por vuelta', self.encoder_marks)
        layout.addWidget(self.linear_config)
        self.linear_config.setVisible(False)
        self.counter_display_unit.currentIndexChanged.connect(self._update_conversion_controls)
        self.linear_source.currentIndexChanged.connect(self._update_conversion_controls)
        self.progress = QtWidgets.QLabel('Selecciona la unidad y pulsa Iniciar comparación.')
        self.progress.setObjectName('subtitle')
        self.progress.setWordWrap(True)
        layout.addWidget(self.progress)
        digits = QtWidgets.QHBoxLayout()
        self.lsv_panel, self.lsv_value = self._make_digit('PROMEDIO LSV · bloque de 100', '— m/min')
        self.counter_panel, self.counter_value = self._make_digit('PROMEDIO PHILIPS · acumulado', '—')
        digits.addWidget(self.lsv_panel)
        digits.addWidget(self.counter_panel)
        layout.addLayout(digits, 1)
        self.status = QtWidgets.QLabel('Conecta el LSV y el contador Philips para comenzar.')
        self.status.setObjectName('comparisonResult')
        self.status.setProperty('comparisonState', 'neutral')
        self.status.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QtWidgets.QHBoxLayout()
        self.start_button = QtWidgets.QPushButton('Iniciar comparación')
        self.start_button.setObjectName('primaryAction')
        self.stop_button = QtWidgets.QPushButton('Detener')
        self.reset_button = QtWidgets.QPushButton('Reiniciar promedio')
        self.stop_button.setEnabled(False)
        actions.addWidget(self.start_button)
        actions.addWidget(self.stop_button)
        actions.addWidget(self.reset_button)
        layout.addLayout(actions)
        self._apply_size('Mediano')

    @staticmethod
    def _make_digit(caption, initial_value):
        panel = QtWidgets.QFrame()
        panel.setObjectName('metricCard')
        panel_layout = QtWidgets.QVBoxLayout(panel)
        title = QtWidgets.QLabel(caption)
        title.setObjectName('metricCaption')
        title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        value = QtWidgets.QLabel(initial_value)
        value.setObjectName('metricValue')
        value.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        value.setMinimumHeight(100)
        panel_layout.addWidget(title)
        panel_layout.addWidget(value, 1)
        return panel, value

    def _apply_size(self, name):
        width, height, point_size = self.SIZE_PRESETS.get(name, self.SIZE_PRESETS['Mediano'])
        self.resize(width, height)
        for value in (self.lsv_value, self.counter_value):
            font = value.font()
            font.setPointSize(point_size)
            font.setBold(True)
            value.setFont(font)

    def _update_conversion_controls(self, *_args):
        is_linear = self.counter_display_unit.currentData() == 'm/min'
        self.linear_config.setVisible(is_linear)
        self.encoder_marks.setEnabled(
            is_linear and self.linear_source.currentData() == 'FREQ A'
        )
        self.encoder_marks.setVisible(self.linear_source.currentData() == 'FREQ A')

    def set_readings(self, lsv_value, counter_value, status, state='neutral'):
        self.lsv_value.setText(lsv_value)
        self.counter_value.setText(counter_value)
        self.status.setText(status)
        self.status.setProperty('comparisonState', state)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    def set_running(self, running):
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        self.counter_display_unit.setEnabled(not running)
        self.linear_source.setEnabled(not running)
        self.roller_diameter_mm.setEnabled(not running)
        self.encoder_marks.setEnabled(
            not running and self.counter_display_unit.currentData() == 'm/min'
            and self.linear_source.currentData() == 'FREQ A'
        )

    def closeEvent(self, event):
        event.ignore()
        self.hide()


class ExcelExportWorker(QtCore.QThread):
    def __init__(self, parent, rows, attempts, **options):
        super().__init__(parent)
        self.source_rows = rows
        self.rows = list(rows)
        self.attempts = list(attempts)
        self.options = options
        self.path = None
        self.error = None

    def run(self):
        try:
            self.path = export_records(self.rows, self.attempts, **self.options)
        except Exception as exc:
            self.error = str(exc)


class Window(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('LSV principal · Arduino TTL / Kistler Trigger')
        self.setMinimumSize(960, 700)
        screen = QtWidgets.QApplication.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            self.resize(max(960, min(1360, available.width() - 40)),
                        max(700, min(900, available.height() - 80)))
        else:
            self.resize(1280, 800)
        self.cfg = ConfigStore()
        self.laser = LSVConnection()
        self.trigger = TriggerController()
        self.philips_counter = PhilipsPM6669()
        self.lsv_preview_worker = None
        self.worker = None
        self.comparison_worker = None
        self.rows = []
        self.final_lengths = []
        self.laser_length_events = []
        self.counter_rows = []
        self.attempts = []
        self.data_exported = True
        self.calibration_worker = None
        self.trigger_timing_calibration_worker = None
        self.experimental_trigger_calibration = None
        self.experimental_trigger_duration_factor = 1.0
        self.calibration_factor = 1.0
        self.pending_calibration_factor = None
        self.last_calibration = None
        self.reset_pending = False
        self._last_sample_ui_update = 0.0
        self._last_rendered_row = None
        self._make_ui()
        self.comparison_view = ComparisonWindow(self)
        self.comparison_progress = self.comparison_view.progress
        self.comparison_summary = self.comparison_view.status
        self.comparison_view.start_button.clicked.connect(self._start_comparison)
        self.comparison_view.stop_button.clicked.connect(self._cancel_comparison)
        self.comparison_view.reset_button.clicked.connect(self._reset_comparison_average)
        self.compare_averages_btn.clicked.connect(self._open_comparison_view)
        self._update_comparison_controls()
        self._populate_ports()
        self._load_settings()
        self._setup_settings_autosave()
        QtCore.QTimer.singleShot(0, self._auto_connect_lsv)
        QtCore.QTimer.singleShot(350, self._detect_philips_counter)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        layout = getattr(self, 'connection_devices_layout', None)
        if layout is not None:
            direction = (
                QtWidgets.QBoxLayout.Direction.TopToBottom
                if self.width() < 1100
                else QtWidgets.QBoxLayout.Direction.LeftToRight
            )
            if layout.direction() != direction:
                layout.setDirection(direction)

    def _make_ui(self):
        central = QtWidgets.QWidget(self)
        central.setObjectName('mainSurface')
        self.setCentralWidget(central)
        outer = QtWidgets.QVBoxLayout(central)
        heading = QtWidgets.QHBoxLayout()
        title_col = QtWidgets.QVBoxLayout()
        header = QtWidgets.QLabel('Monitor LSV')
        font = header.font(); font.setPointSize(19); font.setBold(True); header.setFont(font)
        subtitle = QtWidgets.QLabel('Adquisición y monitoreo de velocidad')
        subtitle.setObjectName('subtitle')
        title_col.addWidget(header); title_col.addWidget(subtitle)
        heading.addLayout(title_col); heading.addStretch()
        self.lsv_indicator = QtWidgets.QPushButton('LSV: Desconectado')
        self.lsv_indicator.setObjectName('connectionBadge')
        self.lsv_indicator.setProperty('connected', 'false')
        self.lsv_indicator.setToolTip('Clic para conectar o desconectar el LSV.')
        self.trigger_indicator = QtWidgets.QPushButton('Trigger: Desconectado')
        self.trigger_indicator.setObjectName('connectionBadge')
        self.trigger_indicator.setProperty('connected', 'false')
        self.trigger_indicator.setToolTip('Clic para conectar o desconectar el trigger.')
        self.counter_indicator = QtWidgets.QPushButton('Contador: Desconectado')
        self.counter_indicator.setObjectName('connectionBadge')
        self.counter_indicator.setProperty('connected', 'false')
        self.counter_indicator.setToolTip('Clic para buscar, conectar o desconectar el contador Philips.')
        heading.addWidget(self.lsv_indicator)
        heading.addWidget(self.trigger_indicator)
        heading.addWidget(self.counter_indicator)
        self.compare_averages_btn = QtWidgets.QPushButton('Abrir comparación')
        self.compare_averages_btn.setToolTip(
            'Abrir la lectura de promedios del LSV y del contador Philips.'
        )
        heading.addWidget(self.compare_averages_btn)
        self.dark_toggle = QtWidgets.QCheckBox('Modo oscuro')
        self.dark_toggle.setToolTip('Cambiar entre tema claro y oscuro')
        heading.addWidget(self.dark_toggle)
        outer.addLayout(heading)
        self.status_text = QtWidgets.QLabel('Esperando conexión con el LSV.')
        self.status_text.setObjectName('statusText')
        self.status_text.setProperty('tone', 'info')
        self.status_text.setWordWrap(True)
        self.status_text.setMinimumHeight(34)
        self.status_text.setMaximumHeight(58)
        outer.addWidget(self.status_text)
        config = QtWidgets.QGroupBox('Comunicación')
        config_layout = QtWidgets.QVBoxLayout(config)
        self.connection = WheelSafeComboBox(); self.connection.addItems(['RS232', 'TCP'])
        self.connection.currentTextChanged.connect(self._update_sampling_mode)
        self.connection.currentTextChanged.connect(self._update_connection_fields)
        self.reader_port = WheelSafeComboBox(); self.reader_port.setEditable(True)
        self.reader_baudrate = WheelSafeComboBox()
        for baud in (9600, 19200, 38400, 57600, 115200, 230400):
            self.reader_baudrate.addItem(str(baud), baud)
        self.reader_baudrate.setToolTip('Para muestreo rápido RS232, usa la velocidad mínima indicada por Polytec para la frecuencia elegida.')
        self.trigger_port = WheelSafeComboBox(); self.trigger_port.setEditable(True)
        self.host = QtWidgets.QLineEdit()
        self.tcpport = WheelSafeSpinBox(); self.tcpport.setRange(1,65535)
        self.connect_laser = QtWidgets.QPushButton('Conectar LSV')
        self.connect_trigger = QtWidgets.QPushButton('Conectar Arduino / trigger')
        self.check_trigger = QtWidgets.QPushButton('Consultar Arduino (sin disparar)')
        self.refresh = QtWidgets.QPushButton('Actualizar puertos')
        lsv_connection_group = QtWidgets.QGroupBox('Laser LSV')
        lsv_form = QtWidgets.QFormLayout(lsv_connection_group)
        lsv_form.setVerticalSpacing(3)
        self.lsv_connection_form = lsv_form
        lsv_form.addRow('Interfaz', self.connection)
        lsv_form.addRow('Puerto serie', self.reader_port)
        lsv_form.addRow('Host TCP', self.host)
        lsv_form.addRow('Puerto TCP', self.tcpport)
        lsv_buttons = QtWidgets.QHBoxLayout()
        lsv_buttons.addWidget(self.connect_laser)
        lsv_buttons.addWidget(self.refresh)
        lsv_form.addRow(lsv_buttons)

        trigger_connection_group = QtWidgets.QGroupBox('Trigger TTL (opcional)')
        trigger_form = QtWidgets.QFormLayout(trigger_connection_group)
        trigger_form.addRow('Puerto Arduino', self.trigger_port)
        trigger_buttons = QtWidgets.QVBoxLayout()
        trigger_buttons.addWidget(self.connect_trigger)
        trigger_buttons.addWidget(self.check_trigger)
        trigger_form.addRow(trigger_buttons)
        self.trigger_optional_note = QtWidgets.QLabel(
            'El trigger puede usarse para enviar pulsos independientes o para sincronizar '
            'una adquisición del LSV.'
        )
        self.trigger_optional_note.setObjectName('subtitle')
        self.trigger_optional_note.setWordWrap(True)
        trigger_form.addRow(self.trigger_optional_note)
        manual_trigger = QtWidgets.QGroupBox('Prueba manual de salidas · Arduino TTL V1')
        manual_grid = QtWidgets.QGridLayout(manual_trigger)
        manual_grid.addWidget(QtWidgets.QLabel('Canal'), 0, 0)
        manual_grid.addWidget(QtWidgets.QLabel('Activar salida'), 0, 1)
        manual_grid.addWidget(QtWidgets.QLabel('Apagar salida'), 0, 2)
        self.manual_d12_high = QtWidgets.QPushButton('D12 HIGH')
        self.manual_d12_low = QtWidgets.QPushButton('D12 LOW')
        self.manual_d10_high = QtWidgets.QPushButton('D10 HIGH')
        self.manual_d10_low = QtWidgets.QPushButton('D10 LOW')
        manual_grid.addWidget(QtWidgets.QLabel('Trigger 1'), 1, 0)
        manual_grid.addWidget(self.manual_d12_high, 1, 1)
        manual_grid.addWidget(self.manual_d12_low, 1, 2)
        manual_grid.addWidget(QtWidgets.QLabel('Trigger 2'), 2, 0)
        manual_grid.addWidget(self.manual_d10_high, 2, 1)
        manual_grid.addWidget(self.manual_d10_low, 2, 2)
        self.manual_buzzer_duration = WheelSafeDoubleSpinBox()
        self.manual_buzzer_duration.setRange(0.000001, 1)
        self.manual_buzzer_duration.setDecimals(6)
        self.manual_buzzer_duration.setSingleStep(0.001)
        self.manual_buzzer_duration.setValue(0.25)
        self.manual_buzzer_duration.setSuffix(' s')
        self.manual_buzzer_button = QtWidgets.QPushButton('Probar buzzer')
        self.manual_reset_trigger = QtWidgets.QPushButton('Apagar todas las salidas')
        manual_grid.addWidget(QtWidgets.QLabel('Buzzer D13'), 3, 0)
        manual_grid.addWidget(self.manual_buzzer_duration, 3, 1)
        manual_grid.addWidget(self.manual_buzzer_button, 3, 2)
        manual_grid.addWidget(self.manual_reset_trigger, 4, 0, 1, 3)
        manual_safety_note = QtWidgets.QLabel(
            'HIGH mantiene la salida activa hasta pulsar LOW o apagar todas las salidas.'
        )
        manual_safety_note.setWordWrap(True)
        manual_grid.addWidget(manual_safety_note, 5, 0, 1, 3)
        self.hardware_safety_note = QtWidgets.QLabel(
            'Antes de activar una salida, verifica niveles lógicos, cableado y estado seguro del equipo.'
        )
        self.hardware_safety_note.setObjectName('subtitle')
        self.hardware_safety_note.setWordWrap(True)
        manual_grid.addWidget(self.hardware_safety_note, 6, 0, 1, 3)
        self.manual_trigger_group = manual_trigger
        auxiliary_output = QtWidgets.QGroupBox('Salida auxiliar Arduino · configurable')
        auxiliary_layout = QtWidgets.QFormLayout(auxiliary_output)
        self.aux_output_pin = WheelSafeComboBox()
        for pin in range(2, 10):
            self.aux_output_pin.addItem(f'D{pin}', pin)
        self.aux_output_pin.setCurrentIndex(self.aux_output_pin.findData(7))
        self.aux_output_duration = WheelSafeDoubleSpinBox()
        self.aux_output_duration.setRange(0.000001, 300)
        self.aux_output_duration.setDecimals(6)
        self.aux_output_duration.setSingleStep(0.1)
        self.aux_output_duration.setValue(1)
        self.aux_output_duration.setSuffix(' s')
        aux_state_buttons = QtWidgets.QHBoxLayout()
        self.aux_output_high = QtWidgets.QPushButton('Activar (HIGH)')
        self.aux_output_low = QtWidgets.QPushButton('Apagar (LOW)')
        self.aux_output_pulse = QtWidgets.QPushButton('Enviar pulso temporizado')
        aux_state_buttons.addWidget(self.aux_output_high)
        aux_state_buttons.addWidget(self.aux_output_low)
        auxiliary_layout.addRow('Pin de salida', self.aux_output_pin)
        auxiliary_layout.addRow('Duración del pulso', self.aux_output_duration)
        auxiliary_layout.addRow(aux_state_buttons)
        auxiliary_layout.addRow(self.aux_output_pulse)
        aux_hint = QtWidgets.QLabel(
            'El pin seleccionado queda HIGH hasta apagarlo; el pulso '
            'temporizado vuelve a LOW al terminar. D0/D1, D10/D12 y D13 están reservados.'
        )
        aux_hint.setObjectName('subtitle')
        aux_hint.setWordWrap(True)
        auxiliary_layout.addRow(aux_hint)
        self.auxiliary_output_group = auxiliary_output
        connection_devices = QtWidgets.QWidget()
        connection_devices_layout = QtWidgets.QHBoxLayout(connection_devices)
        connection_devices_layout.setContentsMargins(0, 0, 0, 0)
        connection_devices_layout.setSpacing(8)
        self.connection_devices_layout = connection_devices_layout
        connection_devices_layout.addWidget(lsv_connection_group, 2)
        config_layout.addWidget(connection_devices)
        connection_advanced, self.connection_advanced_toggle, connection_advanced_content = (
            self._collapsible_section('Avanzado: red y baudios')
        )
        connection_advanced_layout = QtWidgets.QVBoxLayout(connection_advanced_content)
        connection_advanced_form = QtWidgets.QFormLayout()
        connection_advanced_form.addRow('Baudios (RS232)', self.reader_baudrate)
        connection_advanced_layout.addLayout(connection_advanced_form)
        config_layout.addWidget(connection_advanced)
        self.ribbon = QtWidgets.QWidget()
        self.ribbon.setObjectName('settingsRibbon')
        ribbon_layout = QtWidgets.QVBoxLayout(self.ribbon)
        ribbon_layout.setContentsMargins(0, 0, 0, 0)
        ribbon_layout.setSpacing(0)
        ribbon_bar = QtWidgets.QHBoxLayout()
        ribbon_bar.setContentsMargins(0, 0, 0, 0)
        ribbon_bar.setSpacing(2)
        self.ribbon_buttons = []
        self.ribbon_stack = QtWidgets.QStackedWidget()
        self.ribbon_stack.setObjectName('settingsRibbonPanel')
        self.ribbon_stack.setMinimumHeight(210)
        self.ribbon_stack.setMaximumHeight(280)
        self.ribbon_stack.hide()
        ribbon_layout.addLayout(ribbon_bar)
        ribbon_layout.addWidget(self.ribbon_stack)
        self.ribbon_bar = ribbon_bar
        self._add_ribbon_page(
            'Conexión', self._scroll_panel(config),
            'Puerto del LSV, conexión y salidas manuales del trigger.',
        )
        outer.addWidget(self.ribbon)

        counter_page = QtWidgets.QWidget()
        counter_layout = QtWidgets.QVBoxLayout(counter_page)
        counter_group = QtWidgets.QGroupBox('Contador Philips PM 6669 · GPIB')
        counter_group_layout = QtWidgets.QVBoxLayout(counter_group)
        self.philips_counter_status = QtWidgets.QLabel('Buscando instrumentos GPIB…')
        self.philips_counter_status.setWordWrap(True)
        self.detect_philips_counter_btn = QtWidgets.QPushButton('Conectar contador Philips')
        self.detect_philips_counter_btn.clicked.connect(self._toggle_philips_counter)
        counter_group_layout.addWidget(self.philips_counter_status)
        counter_group_layout.addWidget(self.detect_philips_counter_btn)
        counter_layout.addWidget(counter_group)

        counter_settings = QtWidgets.QGroupBox('Configuración de medición PM 6669')
        counter_form = QtWidgets.QFormLayout(counter_settings)
        self.counter_function = WheelSafeComboBox()
        for function in ('FREQ A', 'FREQ B', 'RPM A', 'PER A', 'WIDTH A', 'PWIDTH A'):
            self.counter_function.addItem(function, function)
        self.counter_measuring_time = WheelSafeDoubleSpinBox()
        self.counter_measuring_time.setRange(0, 10)
        self.counter_measuring_time.setDecimals(2)
        self.counter_measuring_time.setSingleStep(0.1)
        self.counter_measuring_time.setValue(1.0)
        self.counter_measuring_time.setSuffix(' s')
        self.counter_measuring_time.setToolTip('0 = SINGLE; de 0.01 a 10 s para tiempo de medición fijo.')
        self.counter_trigger_mode = WheelSafeComboBox()
        self.counter_trigger_mode.addItem('Libre · Free-Run', False)
        self.counter_trigger_mode.addItem('Disparada · Triggered', True)
        self.counter_timeout = WheelSafeDoubleSpinBox()
        self.counter_timeout.setRange(0, 25.5)
        self.counter_timeout.setDecimals(1)
        self.counter_timeout.setSingleStep(0.1)
        self.counter_timeout.setValue(0)
        self.counter_timeout.setSuffix(' s')
        self.counter_trigger_mode.currentIndexChanged.connect(
            lambda *_: self.counter_timeout.setEnabled(
                bool(self.counter_trigger_mode.currentData())
            )
        )
        self.counter_timeout.setEnabled(False)
        self.counter_output_mode = WheelSafeComboBox()
        for label, mode in (
            ('Normal · compensación activa', 0),
            ('Corto · compensación activa', 1),
            ('Normal · sin compensación', 2),
            ('Corto · sin compensación', 3),
        ):
            self.counter_output_mode.addItem(label, mode)
        self.counter_form_hint = QtWidgets.QLabel(
            'El modo High-Speed Dump (OUTM 4) se excluye porque requiere tratar registros binarios y puede dejar el contador transmitiendo.'
        )
        self.counter_form_hint.setWordWrap(True)
        self.apply_counter_settings_btn = QtWidgets.QPushButton('Aplicar opciones al contador')
        self.apply_counter_settings_btn.setEnabled(False)
        self.measure_counter_btn = QtWidgets.QPushButton('Tomar lectura')
        self.measure_counter_btn.setEnabled(False)
        self.counter_result = QtWidgets.QLabel('Sin lectura')
        self.counter_result.setObjectName('metricValue')
        self.apply_counter_settings_btn.clicked.connect(self._apply_counter_settings)
        self.measure_counter_btn.clicked.connect(self._measure_counter_once)
        counter_form.addRow('Función', self.counter_function)
        counter_form.addRow('Tiempo de medición', self.counter_measuring_time)
        counter_form.addRow(self.apply_counter_settings_btn, self.measure_counter_btn)
        counter_form.addRow('Resultado', self.counter_result)
        counter_layout.addWidget(counter_settings)
        counter_advanced, self.counter_advanced_toggle, counter_advanced_content = (
            self._collapsible_section('Avanzado: trigger y formato de lectura')
        )
        counter_advanced_form = QtWidgets.QFormLayout(counter_advanced_content)
        counter_advanced_form.addRow('Modo', self.counter_trigger_mode)
        counter_advanced_form.addRow('Timeout (0 = apagado)', self.counter_timeout)
        counter_advanced_form.addRow('Formato de salida', self.counter_output_mode)
        counter_advanced_form.addRow(self.counter_form_hint)
        counter_layout.addWidget(counter_advanced)
        counter_layout.addStretch(1)
        self.counter_ribbon_page = self._scroll_panel(counter_page)
        self.comparison_lsv_batch_count = 0
        self.comparison_latest_lsv_average = None
        self.comparison_counter_average = None
        self.comparison_counter_unit = None
        self.comparison_counter_count = 0

        plan_group=QtWidgets.QGroupBox('Plan de adquisición')
        plan=QtWidgets.QVBoxLayout(plan_group)
        self.duration = WheelSafeDoubleSpinBox()
        self.duration.setDecimals(3)
        self.duration.setRange(0.5, 3600)
        self.duration.setSingleStep(0.1)
        self.duration.setValue(20)
        self._duration_scale = 1
        self.duration.setToolTip(
            'Para cambiar el tiempo, haz clic en el número y escribe el valor o usa las flechas. '
            'La rueda del mouse desplaza el panel y no modifica el tiempo.'
        )
        self.cycles=WheelSafeSpinBox();self.cycles.setRange(1,10000);self.cycles.setValue(3)
        self.pause=WheelSafeDoubleSpinBox();self.pause.setRange(0,3600);self.pause.setValue(3);self.pause.setSuffix(' s')
        self.sampleperiod=WheelSafeDoubleSpinBox();self.sampleperiod.setDecimals(2);self.sampleperiod.setRange(.5,5);self.sampleperiod.setValue(.5);self.sampleperiod.setSuffix(' s')
        self.offset=WheelSafeDoubleSpinBox();self.offset.setDecimals(3);self.offset.setRange(-20,20);self.offset.setSingleStep(.01);self.offset.setValue(0);self.offset.setSuffix(' s')
        self.divisor=WheelSafeSpinBox();self.divisor.setRange(1,1024);self.divisor.setValue(16)
        self.laser_sampling_mode = WheelSafeComboBox()
        self.laser_sampling_mode.addItem('Fast · frecuencia alta', 'fast')
        self.laser_sampling_mode.addItem('Slow · intervalos largos', 'slow')
        self.laser_sample_frequency = WheelSafeSpinBox()
        self.laser_sample_frequency.setRange(2, 1024)
        self.laser_sample_frequency.setValue(64)
        self.laser_sample_frequency.setSuffix(' Hz')
        self.laser_sample_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.laser_sample_slider.setRange(2, 1024)
        self.laser_sample_slider.setValue(64)
        self.laser_sample_slider.setTickInterval(64)
        frequency_controls = QtWidgets.QWidget()
        frequency_controls_layout = QtWidgets.QHBoxLayout(frequency_controls)
        frequency_controls_layout.setContentsMargins(0, 0, 0, 0)
        frequency_controls_layout.addWidget(self.laser_sample_frequency)
        frequency_controls_layout.addWidget(self.laser_sample_slider, 1)
        self.laser_sample_rate_hint = QtWidgets.QLabel()
        synchronization_group = QtWidgets.QGroupBox('Sincronización de adquisición')
        synchronization_form = QtWidgets.QFormLayout(synchronization_group)
        synchronization_form.addRow('Desfase manual (sin calibrar)', self.offset)
        synchronization_form.addRow('Divisor DAQ (referencia)', self.divisor)

        self.stage_mode = QtWidgets.QCheckBox('Esperar objetivos por etapas')
        self.stage_reference = WheelSafeComboBox()
        self.stage_reference.addItem('LSV', 'lsv')
        self.stage_reference.addItem('Contador Philips PM 6669', 'philips')
        self.stage_unit = WheelSafeComboBox()
        for unit, label in STAGE_UNITS:
            self.stage_unit.addItem(label, unit)
        self.stage_unit.setToolTip(
            'Los objetivos se convierten internamente a m/min. RPM y Hz usan el diámetro '
            'del rodillo; Hz también usa las marcas por vuelta configuradas en Comparación.'
        )
        self._stage_table_unit = 'm_min'
        self.stage_table = QtWidgets.QTableWidget(0, 3)
        self.stage_table.setHorizontalHeaderLabels(['Etapa', 'Objetivo (m/min)', 'Margen (%)'])
        self.stage_table.verticalHeader().setVisible(False)
        self.stage_table.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.stage_table.setMaximumHeight(280)
        self.stage_table.setMinimumHeight(132)
        self.stage_table.verticalHeader().setDefaultSectionSize(42)
        self.stage_table.horizontalHeader().setSectionResizeMode(
            0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents
        )
        self.stage_table.horizontalHeader().setSectionResizeMode(
            1, QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.stage_table.horizontalHeader().setSectionResizeMode(
            2, QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.stage_add_btn = QtWidgets.QPushButton('Agregar etapa')
        self.stage_remove_btn = QtWidgets.QPushButton('Quitar etapa')
        stage_actions = QtWidgets.QHBoxLayout()
        stage_actions.addWidget(self.stage_add_btn)
        stage_actions.addWidget(self.stage_remove_btn)
        stage_group = QtWidgets.QGroupBox('Secuencia de etapas')
        stage_layout = QtWidgets.QVBoxLayout(stage_group)
        stage_layout.addWidget(self.stage_mode)
        stage_layout.addWidget(QtWidgets.QLabel(
            'Elige una referencia para todo el ciclo. Cada ciclo recorre la lista en orden; '
            'cada medición inicia cuando la referencia permanece dentro del objetivo y su '
            'margen durante el tiempo estable configurado. Si no llega al margen, pulsa Fin '
            'para cancelar la espera.'
        ))
        stage_options = QtWidgets.QFormLayout()
        stage_options.addRow('Dispositivo de referencia', self.stage_reference)
        stage_options.addRow('Unidad de los objetivos', self.stage_unit)
        stage_layout.addLayout(stage_options)
        stage_layout.addWidget(self.stage_table)
        stage_layout.addLayout(stage_actions)
        self.stage_add_btn.clicked.connect(
            lambda _checked=False: self._add_acquisition_stage()
        )
        self.stage_remove_btn.clicked.connect(self._remove_acquisition_stage)
        self.stage_mode.toggled.connect(self._set_stage_controls_enabled)
        self.stage_reference.currentIndexChanged.connect(self._schedule_settings_save)
        self.stage_unit.currentIndexChanged.connect(self._change_stage_unit)
        self.stage_table.cellChanged.connect(self._schedule_settings_save)
        # Las salidas seleccionables comparten el ancho/tiempo activo.
        self.trigger_pulse_width = WheelSafeDoubleSpinBox()
        self.trigger_pulse_width.setRange(0, 300)
        self.trigger_pulse_width.setDecimals(4)
        self.trigger_pulse_width.setSingleStep(0.001)
        self.trigger_pulse_width.setValue(0)
        self.trigger_pulse_width.setSuffix(' s')
        self.trigger_pulse_width.setToolTip(
            'Duración de cada salida HIGH. Admite hasta 600 s (10 minutos).'
        )
        # Alias conservados para lectores y configuraciones de versiones previas.
        self.pulse12 = self.trigger_pulse_width
        self.pulse10 = self.trigger_pulse_width
        self.trigger_measure_d12 = QtWidgets.QCheckBox('D12')
        self.trigger_measure_d10 = QtWidgets.QCheckBox('D10')
        self.trigger_measure_aux = QtWidgets.QCheckBox('Usar salida auxiliar D7')
        self.trigger_measure_d12.setChecked(True)
        self.trigger_measure_d10.setChecked(True)
        self.trigger_measure_aux.setToolTip(
            'Activa la salida auxiliar seleccionada abajo, en “Salida auxiliar Arduino”.'
        )
        trigger_output_picker = QtWidgets.QWidget()
        trigger_output_picker_layout = QtWidgets.QHBoxLayout(trigger_output_picker)
        trigger_output_picker_layout.setContentsMargins(0, 0, 0, 0)
        trigger_output_picker_layout.setSpacing(18)
        trigger_output_picker_layout.addWidget(self.trigger_measure_d12)
        trigger_output_picker_layout.addWidget(self.trigger_measure_d10)
        trigger_output_picker_layout.addWidget(self.trigger_measure_aux)
        trigger_output_picker_layout.addStretch(1)
        self.trigger_output_picker = trigger_output_picker
        self.trigger_pulse_mode = WheelSafeComboBox()
        self.trigger_pulse_mode.addItem('Dos pulsos: inicio y final', 'two_pulses')
        self.trigger_pulse_mode.addItem('Mantener activo durante la medición', 'hold')
        self.trigger_pulse_width_label = QtWidgets.QLabel(
            'Duración por salida seleccionada'
        )
        self.trigger_auto_duration_display = QtWidgets.QLineEdit()
        self.trigger_auto_duration_display.setReadOnly(True)
        self.trigger_auto_duration_display.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.trigger_auto_duration_display.setAccessibleName(
            'Duración TTL automática calculada'
        )
        duration_editor = QtWidgets.QWidget()
        duration_editor_layout = QtWidgets.QHBoxLayout(duration_editor)
        duration_editor_layout.setContentsMargins(0, 0, 0, 0)
        duration_editor_layout.addWidget(self.trigger_pulse_width)
        duration_editor_layout.addWidget(self.trigger_auto_duration_display)
        self.trigger_delay_label = QtWidgets.QLabel('Pausa LOW entre pulsos')
        self.trigger_delay_us = WheelSafeDoubleSpinBox()
        self.trigger_delay_us.setRange(0, 300)
        self.trigger_delay_us.setDecimals(4)
        self.trigger_delay_us.setSingleStep(0.001)
        self.trigger_delay_us.setValue(0)
        self.trigger_delay_us.setSuffix(' s')
        self.trigger_delay_us.setToolTip(
            'Tiempo en nivel bajo después de terminar el primer pulso y antes del segundo. '
            'El segundo empieza tras duración del pulso + esta pausa. '
            'Admite hasta 600 s; la duración total debe caber en el tiempo objetivo. '
            'Resolución visible: 0.0001 s.'
        )
        self.trigger_pulse_width.setToolTip(
            'Duración de cada pulso en segundos (resolución visible: 0.0001 s). '
            'El valor queda fijo durante una medición; pulsa Fin para cambiarlo.'
        )
        ttl_settings_group = QtWidgets.QGroupBox('Pulso TTL Arduino V1 · opcional')
        self.trigger_group = ttl_settings_group
        ttl_settings = QtWidgets.QFormLayout(ttl_settings_group)
        ttl_settings.addRow('Salidas al medir', self.trigger_output_picker)
        ttl_settings.addRow('Modo de salida', self.trigger_pulse_mode)
        ttl_settings.addRow(self.trigger_pulse_width_label, duration_editor)
        ttl_settings.addRow(self.trigger_delay_label, self.trigger_delay_us)
        self.trigger_sync_note = QtWidgets.QLabel()
        self.trigger_sync_note.setObjectName('subtitle')
        self.trigger_sync_note.setWordWrap(True)
        ttl_settings.addRow(self.trigger_sync_note)
        pulse_mode_hint = QtWidgets.QLabel(
            'Marca una o varias salidas. “Salida auxiliar” utiliza el pin configurado abajo; '
            'las salidas seleccionadas se disparan coordinadas en cada ciclo.'
        )
        pulse_mode_hint.setWordWrap(True)
        self.pulse_mode_hint = pulse_mode_hint
        ttl_settings.addRow(pulse_mode_hint)
        self.trigger_auto_on_start = QtWidgets.QCheckBox(
            'Al iniciar, disparar TTL y grabar sincronizados'
        )
        self.trigger_auto_on_start.setChecked(False)
        self.trigger_auto_on_start.setToolTip(
            'Activado: el botón principal prepara el LSV y envía los canales seleccionados '
            'en cada ciclo. Desactivado: el botón principal graba solo el LSV.'
        )
        self.trigger_auto_note = QtWidgets.QLabel()
        self.trigger_auto_note.setObjectName('subtitle')
        self.trigger_auto_note.setWordWrap(True)
        sync_start_group = QtWidgets.QGroupBox('Inicio de la medición')
        sync_start_layout = QtWidgets.QVBoxLayout(sync_start_group)
        sync_start_layout.setContentsMargins(8, 6, 8, 6)
        sync_start_layout.addWidget(self.trigger_auto_on_start)
        sync_start_layout.addWidget(self.trigger_auto_note)
        self.trigger_sync_start_group = sync_start_group
        ttl_settings.insertRow(0, sync_start_group)
        self.manual_trigger_pulse_btn = QtWidgets.QPushButton('Enviar pulso individual')
        self.manual_trigger_pulse_btn.setToolTip(
            'Envía el pulso por la salida seleccionada; si eliges iniciar medición, '
            'arma primero el LSV y sincroniza el registro con el disparo.'
        )
        self.manual_trigger_starts_measurement = QtWidgets.QCheckBox(
            'Iniciar medición del LSV con este disparo'
        )
        self.manual_trigger_starts_measurement.setToolTip(
            'Desactivado: solo envía y registra el modo TTL elegido. Activado: envía '
            'ese mismo modo y ejecuta la adquisición configurada en el monitor.'
        )
        ttl_settings.addRow(self.manual_trigger_pulse_btn)
        ttl_settings.addRow(self.manual_trigger_starts_measurement)
        self.pulse12.valueChanged.connect(self._update_connection_mode)
        self.pulse10.valueChanged.connect(self._update_connection_mode)
        self.trigger_delay_us.valueChanged.connect(self._update_connection_mode)
        self.trigger_delay_us.valueChanged.connect(self._update_trigger_pulse_controls)
        self.trigger_buzzer_on_complete = QtWidgets.QCheckBox('Activar buzzer cuando termine el pulso TTL')
        self.trigger_buzzer_on_complete.setToolTip(
            'El buzzer se activa al terminar el pulso de las salidas seleccionadas.'
        )
        self.trigger_buzzer_duration = WheelSafeDoubleSpinBox()
        self.trigger_buzzer_duration.setRange(0, 1)
        self.trigger_buzzer_duration.setDecimals(6)
        self.trigger_buzzer_duration.setSingleStep(0.001)
        self.trigger_buzzer_duration.setValue(0.005)
        self.trigger_buzzer_duration.setSuffix(' s')
        ttl_settings.addRow(self.trigger_buzzer_on_complete)
        ttl_settings.addRow('Duración buzzer', self.trigger_buzzer_duration)
        self.trigger_status_label = QtWidgets.QLabel('Firmware trigger sin verificar.')
        self.trigger_status_label.setWordWrap(True)
        ttl_settings.addRow(self.trigger_status_label)

        timing_calibration = QtWidgets.QGroupBox('Calibración de tiempo TTL · Experimental')
        timing_calibration_form = QtWidgets.QFormLayout(timing_calibration)
        self.trigger_timing_target = WheelSafeDoubleSpinBox()
        self.trigger_timing_target.setRange(5, 600)
        self.trigger_timing_target.setDecimals(1)
        self.trigger_timing_target.setSingleStep(1)
        self.trigger_timing_target.setValue(60)
        self.trigger_timing_target.setSuffix(' s')
        self.trigger_timing_repetitions = WheelSafeComboBox()
        self.trigger_timing_repetitions.addItem('2 referencias + 1 verificación', 2)
        self.trigger_timing_repetitions.addItem('3 referencias + 1 verificación', 3)
        self.trigger_timing_repetitions.setCurrentIndex(1)
        timing_calibration_form.addRow('Tiempo de referencia', self.trigger_timing_target)
        timing_calibration_form.addRow('Repeticiones', self.trigger_timing_repetitions)
        self.trigger_timing_estimate = QtWidgets.QLabel()
        self.trigger_timing_estimate.setObjectName('subtitle')
        self.trigger_timing_estimate.setWordWrap(True)
        timing_calibration_form.addRow(self.trigger_timing_estimate)
        self.trigger_timing_apply = QtWidgets.QCheckBox(
            'Aplicar corrección a las mediciones sincronizadas de esta sesión'
        )
        self.trigger_timing_apply.setChecked(True)
        self.trigger_timing_apply.setToolTip(
            'Usa el factor medido solo para ajustar el ancho de los pulsos TTL '
            'en esta sesión. No se guarda ni cambia el tiempo objetivo de medición.'
        )
        timing_calibration_form.addRow(self.trigger_timing_apply)
        self.trigger_timing_result = QtWidgets.QLabel(
            'Sin calibración. La duración original del TTL permanece sin cambios.'
        )
        self.trigger_timing_result.setWordWrap(True)
        timing_calibration_form.addRow(self.trigger_timing_result)
        timing_calibration_note = QtWidgets.QLabel(
            'Envía pulsos mantenidos por las salidas marcadas arriba y observa su ventana '
            'en el LSV. No inicia ni guarda una medición. La corrección es experimental '
            'y solo aplica a este LSV y Arduino mientras sigan conectados.'
        )
        timing_calibration_note.setObjectName('subtitle')
        timing_calibration_note.setWordWrap(True)
        timing_calibration_form.addRow(timing_calibration_note)
        timing_calibration_actions = QtWidgets.QHBoxLayout()
        self.trigger_timing_calibrate_btn = QtWidgets.QPushButton(
            'Calibrar tiempo TTL (experimental)'
        )
        self.trigger_timing_cancel_btn = QtWidgets.QPushButton('Cancelar prueba')
        self.trigger_timing_cancel_btn.setEnabled(False)
        self.trigger_timing_cancel_btn.setVisible(False)
        timing_calibration_actions.addWidget(self.trigger_timing_calibrate_btn)
        timing_calibration_actions.addWidget(self.trigger_timing_cancel_btn)
        timing_calibration_form.addRow(timing_calibration_actions)
        self.trigger_timing_calibration_group = timing_calibration
        self.trigger_timing_target.valueChanged.connect(
            self._update_trigger_timing_estimate
        )
        self.trigger_timing_repetitions.currentIndexChanged.connect(
            self._update_trigger_timing_estimate
        )
        self.trigger_timing_apply.toggled.connect(
            self._apply_experimental_trigger_timing_correction
        )
        self.trigger_timing_calibrate_btn.clicked.connect(
            self._start_trigger_timing_calibration
        )
        self.trigger_timing_cancel_btn.clicked.connect(
            self._cancel_trigger_timing_calibration
        )
        self._update_trigger_timing_estimate()

        cycle_group = QtWidgets.QGroupBox('Repeticiones')
        cycle_form = QtWidgets.QFormLayout(cycle_group)
        cycle_form.addRow('Ciclos de medición', self.cycles)
        self.pause_label = QtWidgets.QLabel('Pausa entre ciclos')
        cycle_form.addRow(self.pause_label, self.pause)
        self.stage_mode_hint = QtWidgets.QLabel()
        self.stage_mode_hint.setObjectName('subtitle')
        self.stage_mode_hint.setWordWrap(True)
        self.stage_mode_hint_button = QtWidgets.QPushButton('Configurar etapas')
        self.stage_mode_hint_button.setAutoDefault(False)
        stage_hint_row = QtWidgets.QHBoxLayout()
        stage_hint_row.addWidget(self.stage_mode_hint, 1)
        stage_hint_row.addWidget(self.stage_mode_hint_button)
        cycle_form.addRow(stage_hint_row)
        plan.addWidget(cycle_group)
        acquisition_advanced, self.acquisition_advanced_toggle, acquisition_advanced_content = (
            self._collapsible_section('Avanzado: etapas, sincronización y trigger')
        )
        acquisition_advanced_layout = QtWidgets.QVBoxLayout(acquisition_advanced_content)
        acquisition_advanced_layout.addWidget(stage_group)
        acquisition_advanced_layout.addWidget(synchronization_group)
        plan.addWidget(acquisition_advanced)
        plan.addStretch(1)
        self.stage_mode.toggled.connect(
            lambda checked: self.acquisition_advanced_toggle.setChecked(True)
            if checked else None
        )
        self.stage_mode_hint_button.clicked.connect(
            lambda: (self.acquisition_advanced_toggle.setChecked(True), self.stage_mode.setFocus())
        )
        self.acquisition_ribbon_page = self._scroll_panel(plan_group)
        self._add_ribbon_page(
            'Adquisición', self.acquisition_ribbon_page,
            'Duración, cantidad, ciclos y etapas de medición.',
        )

        trigger_page = QtWidgets.QWidget()
        trigger_layout = QtWidgets.QVBoxLayout(trigger_page)
        trigger_layout.addWidget(trigger_connection_group)
        trigger_layout.addWidget(ttl_settings_group)
        trigger_layout.addWidget(timing_calibration)
        trigger_layout.addWidget(manual_trigger)
        trigger_layout.addWidget(auxiliary_output)
        trigger_layout.addStretch(1)
        self.trigger_ribbon_page = self._scroll_panel(trigger_page)
        self._add_ribbon_page(
            'Trigger', self.trigger_ribbon_page,
            'Conexión Arduino, modos de pulso, duración y prueba manual.',
        )

        laser_page = QtWidgets.QWidget()
        laser_layout = QtWidgets.QVBoxLayout(laser_page)
        laser_advanced, self.laser_advanced_toggle, self.laser_advanced_content = (
            self._collapsible_section('Avanzado: muestreo y parámetros del sensor')
        )
        laser_advanced_layout = QtWidgets.QVBoxLayout(self.laser_advanced_content)
        sampling_group = QtWidgets.QGroupBox('Muestreo del LSV')
        sampling_form = QtWidgets.QFormLayout(sampling_group)
        sampling_form.addRow('Modo de muestreo', self.laser_sampling_mode)
        sampling_form.addRow('Frecuencia Fast', frequency_controls)
        sampling_form.addRow(self.laser_sample_rate_hint)
        sampling_form.addRow('Intervalo Slow', self.sampleperiod)
        laser_advanced_layout.addWidget(sampling_group)

        unit_group = QtWidgets.QGroupBox('Unidades del sensor')
        unit_layout = QtWidgets.QFormLayout(unit_group)
        self.laser_unit = WheelSafeComboBox()
        self.laser_unit.addItem('ISO · m/min', 0)
        self.laser_unit.addItem('US · ft/min', 1)
        self.laser_unit.setToolTip('La velocidad y la longitud del sensor se convierten a m/min y metros para mostrarlas en unidades métricas.')
        unit_layout.addRow('Unidad base del LSV', self.laser_unit)
        laser_advanced_layout.addWidget(unit_group)

        length_group = QtWidgets.QGroupBox('Medición de longitud del LSV')
        length_form = QtWidgets.QFormLayout(length_group)
        self.laser_length_trigger = WheelSafeComboBox()
        self.laser_length_trigger.addItem('Sin disparo · solo velocidad', 0)
        self.laser_length_trigger.addItem('Trigger externo', 1)
        self.laser_length_trigger.addItem('Material Detect', 2)
        self.laser_length_trigger.addItem('Cut Mode', 3)
        self.laser_length_trigger.addItem('Remoto · controlar con Iniciar/Fin', 4)
        self.laser_length_trigger.setToolTip(
            'Remote permite que Iniciar/Fin de esta aplicación arranquen y detengan '
            'la longitud interna del LSV. Usa otra fuente si tienes sensores externos.'
        )
        self.laser_length_hint = QtWidgets.QLabel()
        self.laser_length_hint.setWordWrap(True)
        self.laser_length_offset = WheelSafeDoubleSpinBox()
        self.laser_length_offset.setRange(-1_000_000, 1_000_000)
        self.laser_length_offset.setDecimals(4)
        self.laser_length_offset.setSuffix(' m')
        self.laser_length_offset.setToolTip('Se guarda en metros; al aplicar se convierte a la unidad base configurada en el sensor.')
        self.laser_length_interpolation = WheelSafeComboBox()
        self.laser_length_interpolation.addItem('0 · mantener última velocidad', 0)
        self.laser_length_interpolation.addItem('1 · interpolación lineal', 1)
        self.laser_last_complete = QtWidgets.QCheckBox('Mostrar última longitud completa en la interfaz de datos')
        self.laser_sync_outputs = QtWidgets.QCheckBox('Sincronizar salidas con el trigger de longitud')
        length_form.addRow('Fuente de disparo de longitud', self.laser_length_trigger)
        length_form.addRow(self.laser_length_hint)
        self.laser_distance_source_hint = QtWidgets.QLabel(
            'La distancia viene del LSV: CURRLEN durante la medición y LEN al cerrar. '
            'La app no la calcula a partir de la velocidad.'
        )
        self.laser_distance_source_hint.setWordWrap(True)
        length_form.addRow(self.laser_distance_source_hint)
        laser_layout.addWidget(length_group)

        length_advanced_group = QtWidgets.QGroupBox('Ajustes avanzados de longitud')
        length_advanced_form = QtWidgets.QFormLayout(length_advanced_group)
        length_advanced_form.addRow('Offset de longitud', self.laser_length_offset)
        length_advanced_form.addRow('Interpolación', self.laser_length_interpolation)
        length_advanced_form.addRow(self.laser_last_complete)
        length_advanced_form.addRow(self.laser_sync_outputs)
        laser_advanced_layout.addWidget(length_advanced_group)

        ext_trigger_group = QtWidgets.QGroupBox('Trigger externo del LSV')
        ext_trigger_form = QtWidgets.QFormLayout(ext_trigger_group)
        self.laser_ext_arm = WheelSafeComboBox()
        self.laser_ext_arm.addItem('Iniciar y detener medición', 0)
        self.laser_ext_arm.addItem('Reiniciar longitud', 1)
        self.laser_ext_logic = WheelSafeComboBox()
        self.laser_ext_logic.addItem('OR · cualquiera activa', 0)
        self.laser_ext_logic.addItem('AND · ambas activas', 1)
        self.laser_ext_mode = WheelSafeComboBox()
        self.laser_ext_mode.addItem('Edge · flanco', 0)
        self.laser_ext_mode.addItem('Level · nivel', 1)
        self.laser_ext_pol1 = WheelSafeComboBox()
        self.laser_ext_pol1.addItem('Activo bajo', 0)
        self.laser_ext_pol1.addItem('Activo alto', 1)
        self.laser_ext_pol2 = WheelSafeComboBox()
        self.laser_ext_pol2.addItem('Activo bajo', 0)
        self.laser_ext_pol2.addItem('Activo alto', 1)
        ext_trigger_form.addRow('Acción', self.laser_ext_arm)
        ext_trigger_form.addRow('Lógica', self.laser_ext_logic)
        ext_trigger_form.addRow('Modo', self.laser_ext_mode)
        ext_trigger_form.addRow('Polaridad entrada 1', self.laser_ext_pol1)
        ext_trigger_form.addRow('Polaridad entrada 2', self.laser_ext_pol2)
        laser_advanced_layout.addWidget(ext_trigger_group)

        velocity_group = QtWidgets.QGroupBox('Medición de velocidad')
        velocity_form = QtWidgets.QFormLayout(velocity_group)
        self.laser_zero_zone = QtWidgets.QCheckBox('Tratar velocidades pequeñas como reposo')
        self.laser_zero_limit = WheelSafeDoubleSpinBox()
        self.laser_zero_limit.setRange(0, 40000)
        self.laser_zero_limit.setDecimals(3)
        self.laser_zero_limit.setSingleStep(0.1)
        self.laser_zero_limit.setToolTip('Límite de velocidad para que el sensor aplique la zona cero.')
        self.laser_zero_limit_label = QtWidgets.QLabel('Límite de zona cero')
        self.laser_average = WheelSafeSpinBox()
        self.laser_average.setRange(1, 255)
        self.laser_average.setToolTip('Promedio móvil interno del LSV. Valores grandes suavizan ruido y reducen respuesta temporal.')
        self.laser_hold = QtWidgets.QCheckBox('Mantener la última velocidad cuando el dato sea inválido')
        self.laser_hold.setToolTip('Si se activa, la app sigue revisando el bit VALID y no acepta muestras inválidas.')
        self.laser_hold_time = WheelSafeSpinBox()
        self.laser_hold_time.setRange(0, 60000)
        self.laser_hold_time.setSuffix(' ms')
        self.laser_hold_time.setToolTip('Ventana para puentear pérdidas breves de señal. El manual recomienda no bajar de 100 ms.')
        self.laser_track_delay = WheelSafeSpinBox()
        self.laser_track_delay.setRange(0, 60000)
        self.laser_track_delay.setSuffix(' ms')
        self.laser_track_delay.setToolTip('Tiempo de señal válida requerido antes de marcar VALID; el manual recomienda mantenerlo bajo.')
        velocity_form.addRow(self.laser_zero_zone)
        velocity_form.addRow(self.laser_zero_limit_label, self.laser_zero_limit)
        velocity_form.addRow('Promedio móvil del sensor (1–255)', self.laser_average)
        velocity_form.addRow(self.laser_hold)
        velocity_form.addRow('Tiempo para puentear pérdidas', self.laser_hold_time)
        velocity_form.addRow('Retardo de validación', self.laser_track_delay)
        laser_advanced_layout.addWidget(velocity_group)
        laser_layout.addWidget(laser_advanced)

        laser_actions = QtWidgets.QHBoxLayout()
        self.read_laser_settings = QtWidgets.QPushButton('Leer ajustes del LSV')
        self.apply_laser_settings = QtWidgets.QPushButton('Aplicar al LSV')
        self.save_laser_flash = QtWidgets.QPushButton('Guardar en memoria del LSV')
        self.apply_laser_settings.setObjectName('primaryAction')
        laser_actions.addWidget(self.read_laser_settings)
        laser_actions.addWidget(self.apply_laser_settings)
        laser_actions.addWidget(self.save_laser_flash)
        laser_actions.addStretch()
        laser_layout.addLayout(laser_actions)
        self.laser_settings_status = QtWidgets.QLabel('Conecta el LSV para leer sus ajustes actuales.')
        self.laser_settings_status.setWordWrap(True)
        laser_layout.addWidget(self.laser_settings_status)
        laser_layout.addStretch(1)
        laser_scroll = QtWidgets.QScrollArea()
        laser_scroll.setWidgetResizable(True)
        laser_scroll.setWidget(laser_page)
        self._add_ribbon_page(
            'LSV', laser_scroll,
            'Unidades, longitud y ajustes de velocidad del sensor.',
        )
        self._add_ribbon_page(
            'Contador', self.counter_ribbon_page,
            'Detección y opciones de medición del Philips PM 6669.',
        )

        self.log=QtWidgets.QPlainTextEdit();self.log.setReadOnly(True)

        self.start_btn=QtWidgets.QPushButton('Iniciar')
        self.stop_btn=QtWidgets.QPushButton('Fin')
        self.stop_btn.setObjectName('stopAction')
        self.stop_btn.setEnabled(False)
        self.export_btn=QtWidgets.QPushButton('Exportar Excel')
        self.export_worker = None
        self.select_folder=QtWidgets.QPushButton('Elegir carpeta')
        self.export_location_label = QtWidgets.QLabel('Sin ubicación seleccionada')
        self.export_location_label.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.export_location_label.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Ignored,
            QtWidgets.QSizePolicy.Policy.Preferred,
        )
        self.start_btn.setObjectName('primaryAction')
        monitor=QtWidgets.QWidget(); monitor_layout=QtWidgets.QVBoxLayout(monitor)
        self.monitor_view = monitor
        work_area = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        work_area.setChildrenCollapsible(False)
        basic = QtWidgets.QGroupBox('Medición')
        basic.setMinimumWidth(350)
        basic.setMaximumWidth(440)
        basic_layout = QtWidgets.QVBoxLayout(basic)
        self.mode_combo = WheelSafeComboBox()
        self.mode_combo.addItem('Por tiempo', 'time')
        self.mode_combo.addItem('Por cantidad de muestras', 'quantity')
        self.quantity_target = WheelSafeSpinBox()
        self.quantity_target.setRange(1, 100000)
        self.quantity_target.setValue(100)
        self.quantity_target.setSuffix(' muestras')
        measurement_form = QtWidgets.QFormLayout()
        measurement_form.setHorizontalSpacing(8)
        measurement_form.setVerticalSpacing(4)
        self.measurement_name = QtWidgets.QLineEdit()
        self.measurement_name.setPlaceholderText('Opcional · nombre automático si queda vacío')
        self.measurement_name.setAccessibleName('Nombre opcional de la medición')
        self.measurement_name.setToolTip(
            'Se usará como nombre del archivo Excel. Si lo dejas vacío, se asignará uno automáticamente.'
        )
        measurement_form.addRow('Nombre de medición', self.measurement_name)
        measurement_form.addRow('Tipo de medición', self.mode_combo)
        self.duration_label = QtWidgets.QLabel('Tiempo objetivo')
        self.quantity_label = QtWidgets.QLabel('Cantidad de lecturas')
        self.duration_unit = WheelSafeComboBox()
        self.duration_unit.addItem('s', 1)
        self.duration_unit.addItem('ms', 1000)
        self.duration_unit.setAccessibleName('Unidad del tiempo objetivo')
        self.duration_unit.setToolTip('Segundos (s) o milisegundos (ms)')
        self.duration_editor = QtWidgets.QWidget()
        duration_layout = QtWidgets.QHBoxLayout(self.duration_editor)
        duration_layout.setContentsMargins(0, 0, 0, 0)
        duration_layout.addWidget(self.duration, 1)
        duration_layout.addWidget(self.duration_unit)
        measurement_form.addRow(self.duration_label, self.duration_editor)
        measurement_form.addRow(self.quantity_label, self.quantity_target)
        basic_layout.addLayout(measurement_form)
        metrics = QtWidgets.QGridLayout()
        self.metric_samples = self._metric(metrics, 'MUESTRAS', '0', 1, 0)
        self._velocity_display_factors = {
            'm/min': 1, 'km/h': 0.06, 'm/s': 1 / 60, 'mm/s': 1000 / 60,
        }
        self._velocity_display_unit = str(self.cfg.get('velocity_display_unit', 'm/min'))
        if self._velocity_display_unit not in self._velocity_display_factors:
            self._velocity_display_unit = 'm/min'
        self.metric_velocity = self._metric(
            metrics, 'VELOCIDAD EN VIVO · ELEGIR UNIDAD ▾', '', 0, 0,
            clickable=True, column_span=2,
        )
        velocity_card = self.metric_velocity.parentWidget()
        velocity_card.setObjectName('liveVelocityCard')
        velocity_card.setAccessibleName('Velocidad actual. Elegir unidad')
        velocity_card.setToolTip('Elegir unidad de velocidad')
        velocity_card.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.metric_velocity.setObjectName('liveVelocityValue')
        self.metric_velocity.setAccessibleName('Velocidad actual registrada')
        velocity_card.clicked.connect(self._show_velocity_unit_menu)
        self._set_display_velocity()
        self.metric_distance = self._metric(
            metrics, 'DISTANCIA DEL LSV', '— m', 2, 0, column_span=2
        )
        self.metric_distance.setToolTip(
            'Lectura de longitud que entrega el LSV (CURRLEN); no se calcula con velocidad y tiempo. '
            'Al cerrar, se muestra LEN final del sensor.'
        )
        self.metric_cycle = self._metric(metrics, 'CICLO', '—', 1, 1)
        basic_layout.addLayout(metrics)
        self.stage_progress_card = QtWidgets.QFrame()
        self.stage_progress_card.setObjectName('stageProgressCard')
        self.stage_progress_card.setProperty('stageState', 'waiting')
        stage_progress_layout = QtWidgets.QVBoxLayout(self.stage_progress_card)
        stage_progress_layout.setContentsMargins(8, 5, 8, 5)
        stage_progress_caption = QtWidgets.QLabel('ESTABILIZADOR DE ETAPA')
        stage_progress_caption.setObjectName('metricCaption')
        self.stage_progress_value = QtWidgets.QLabel('Esperando inicio de la secuencia.')
        self.stage_progress_value.setObjectName('stageProgressValue')
        self.stage_progress_value.setWordWrap(True)
        self.stage_progress_value.setAccessibleName(
            'Estado del margen y estabilizador de etapa'
        )
        stage_progress_layout.addWidget(stage_progress_caption)
        stage_progress_layout.addWidget(self.stage_progress_value)
        self.stage_progress_card.hide()
        metrics.addWidget(self.stage_progress_card, 2, 0, 1, 2)
        self.remaining_card = QtWidgets.QFrame()
        self.remaining_card.setObjectName('metricCard')
        remaining_layout = QtWidgets.QHBoxLayout(self.remaining_card)
        remaining_layout.setContentsMargins(8, 5, 8, 5)
        remaining_caption = QtWidgets.QLabel('TIEMPO RESTANTE')
        remaining_caption.setObjectName('metricCaption')
        self.remaining_value = QtWidgets.QLabel('—')
        self.remaining_value.setObjectName('metricValue')
        self.remaining_value.setAccessibleName('Tiempo restante de medición')
        self.remaining_value.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight |
                                          QtCore.Qt.AlignmentFlag.AlignVCenter)
        font = self.remaining_value.font()
        font.setPointSize(max(font.pointSize(), 16))
        font.setBold(True)
        self.remaining_value.setFont(font)
        remaining_layout.addWidget(remaining_caption)
        remaining_layout.addStretch(1)
        remaining_layout.addWidget(self.remaining_value)
        metrics.addWidget(self.remaining_card, 3, 0, 1, 2)
        self._remaining_deadline = None
        self.remaining_timer = QtCore.QTimer(self)
        self.remaining_timer.setInterval(100)
        self.remaining_timer.timeout.connect(self._update_remaining_display)
        self.trigger_pulse_card = QtWidgets.QFrame()
        self.trigger_pulse_card.setObjectName('metricCard')
        pulse_card_layout = QtWidgets.QVBoxLayout(self.trigger_pulse_card)
        pulse_card_layout.setContentsMargins(8, 5, 8, 5)
        pulse_caption = QtWidgets.QLabel('PULSO TTL PROGRAMADO')
        pulse_caption.setObjectName('metricCaption')
        self.trigger_pulse_value = QtWidgets.QLabel('Sin pulso en esta medición')
        self.trigger_pulse_value.setWordWrap(True)
        self.trigger_pulse_value.setAccessibleName('Estado del pulso TTL')
        pulse_card_layout.addWidget(pulse_caption)
        pulse_card_layout.addWidget(self.trigger_pulse_value)
        self.trigger_pulse_card.hide()
        metrics.addWidget(self.trigger_pulse_card, 4, 0, 1, 2)
        self._trigger_pulse_deadline = None
        self.trigger_pulse_timer = QtCore.QTimer(self)
        self.trigger_pulse_timer.setInterval(100)
        self.trigger_pulse_timer.timeout.connect(self._update_trigger_pulse_countdown)
        self.length_closure_card = QtWidgets.QFrame()
        self.length_closure_card.setObjectName('metricCard')
        closure_layout = QtWidgets.QVBoxLayout(self.length_closure_card)
        closure_layout.setContentsMargins(8, 5, 8, 5)
        closure_caption = QtWidgets.QLabel('DURACIÓN DEL PULSO (LSV)')
        closure_caption.setObjectName('metricCaption')
        self.length_closure_value = QtWidgets.QLabel('Esperando el pulso del LSV.')
        self.length_closure_value.setObjectName('metricValue')
        self.length_closure_value.setWordWrap(True)
        self.length_closure_value.setAccessibleName(
            'Duración observada del pulso TTL por el LSV'
        )
        self.length_closure_value.setToolTip(
            'Mide el intervalo entre la primera muestra del LSV que reporta longitud '
            'activa y la primera que la reporta inactiva. La resolución depende de '
            'la frecuencia del flujo; no es una marca eléctrica directa del pin TTL.'
        )
        closure_layout.addWidget(closure_caption)
        closure_layout.addWidget(self.length_closure_value)
        metrics.addWidget(self.length_closure_card, 5, 0, 1, 2)
        self.start_btn.setMinimumHeight(40)
        self.stop_btn.setMinimumHeight(40)
        self.reset_btn = QtWidgets.QPushButton('Reiniciar')
        secondary_actions = QtWidgets.QHBoxLayout()
        secondary_actions.addWidget(self.stop_btn, 1)
        secondary_actions.addWidget(self.reset_btn, 1)
        calibration = QtWidgets.QGroupBox('Calibración en vivo')
        calibration_layout = QtWidgets.QVBoxLayout(calibration)
        self.reference_counter = WheelSafeDoubleSpinBox()
        self.reference_counter.setDecimals(3)
        self.reference_counter.setRange(0.001, 1000000)
        self.reference_counter.setValue(1200)
        self.reference_counter.setSuffix(' m/min')
        self.calibrate_btn = QtWidgets.QPushButton('Tomar 100 lecturas')
        self.calibrate_btn.setToolTip('Promedia 100 lecturas del LSV y las compara con el contador de referencia.')
        self.calibration_result = QtWidgets.QLabel('Referencia: contador · Sin calibración')
        self.calibration_result.setWordWrap(True)
        self.correct_btn = QtWidgets.QPushButton('Corregir medición')
        self.correct_btn.setEnabled(False)
        calibration_layout.addWidget(QtWidgets.QLabel('Referencia del contador'))
        calibration_layout.addWidget(self.reference_counter)
        calibration_layout.addWidget(self.calibrate_btn)
        calibration_layout.addWidget(self.calibration_result)
        calibration_layout.addWidget(self.correct_btn)
        self.calibration_group = calibration
        calibration.setParent(self)
        calibration.hide()
        basic_scroll = QtWidgets.QScrollArea()
        basic_scroll.setWidgetResizable(True)
        basic_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        basic_scroll.setWidget(basic)
        self.measurement_controls_scroll = basic_scroll
        measurement_panel = QtWidgets.QWidget()
        measurement_panel_layout = QtWidgets.QVBoxLayout(measurement_panel)
        measurement_panel_layout.setContentsMargins(0, 0, 0, 0)
        measurement_panel_layout.setSpacing(4)
        measurement_panel_layout.addWidget(basic_scroll, 1)
        # Las acciones primarias quedan fijas; desplazar controles no debe ocultar Iniciar.
        measurement_panel_layout.addWidget(self.start_btn)
        measurement_panel_layout.addLayout(secondary_actions)
        measurement_panel.setMinimumWidth(366)
        self.measurement_panel = measurement_panel
        chart_box=QtWidgets.QGroupBox('Tendencias'); chart_layout=QtWidgets.QVBoxLayout(chart_box)
        chart_actions = QtWidgets.QHBoxLayout()
        chart_actions.addStretch(1)
        self.full_chart_btn = QtWidgets.QPushButton('Ver gráfica completa')
        self.full_chart_btn.setToolTip(
            'Abrir una ventana maximizada con todo el historial de la medición.'
        )
        chart_actions.addWidget(self.full_chart_btn)
        chart_layout.addLayout(chart_actions)
        self.chart=TrendPlot(); chart_layout.addWidget(self.chart)
        self.full_chart_dialog = None
        work_area.addWidget(measurement_panel)
        work_area.addWidget(chart_box)
        work_area.setStretchFactor(0, 0)
        work_area.setStretchFactor(1, 1)
        work_area.setSizes([380, 900])
        quick_box = QtWidgets.QGroupBox('Últimas mediciones')
        quick_layout = QtWidgets.QVBoxLayout(quick_box)
        self.quick_table = QtWidgets.QTableWidget(0, 4)
        self.quick_table.setHorizontalHeaderLabels(('Muestra', 'Tiempo (s)', 'Velocidad (m/min)', 'Distancia LSV (m)'))
        self.quick_table.setToolTip(
            'La distancia se recibe del LSV: CURRLEN durante la medición y LEN en la fila Cierre.'
        )
        self.quick_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.quick_table.setMaximumHeight(160)
        self.quick_table.setMinimumHeight(58)
        self.quick_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.quick_table.verticalHeader().setDefaultSectionSize(34)
        self.quick_table.verticalHeader().setVisible(False)
        self.quick_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        quick_layout.addWidget(self.quick_table)
        quick_actions = QtWidgets.QHBoxLayout()
        quick_actions.addWidget(self.export_btn)
        copy_files = QtWidgets.QPushButton('Copiar mediciones…')
        copy_files.clicked.connect(self._copy_measurement_files)
        quick_actions.addWidget(copy_files)
        copy_txt = QtWidgets.QPushButton('Copiar TXT del LSV…')
        copy_txt.clicked.connect(self._copy_lsv_txt)
        quick_actions.addWidget(copy_txt)
        quick_actions.addWidget(self.select_folder)
        quick_actions.addWidget(self.export_location_label, 1)
        quick_layout.addLayout(quick_actions)
        quick_box.setMinimumHeight(150)
        monitor_splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        monitor_splitter.setChildrenCollapsible(False)
        monitor_splitter.addWidget(work_area)
        monitor_splitter.addWidget(quick_box)
        monitor_splitter.setStretchFactor(0, 1)
        monitor_splitter.setStretchFactor(1, 0)
        monitor_splitter.setSizes([680, 150])
        monitor_layout.addWidget(monitor_splitter, 1)
        self.table=QtWidgets.QTableWidget(0,6)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setHorizontalHeaderLabels(('Ciclo','Etapa / intento','Tiempo bruto (s)','Tiempo alineado (s)','Velocidad (m/min)','Distancia LSV (m)'))
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.setAlternatingRowColors(True)
        data_page=QtWidgets.QWidget(); data_layout=QtWidgets.QVBoxLayout(data_page)
        data_hint = QtWidgets.QLabel(
            'Vista reciente limitada para mantener fluida la pantalla; Excel conserva todas las muestras.'
        )
        data_hint.setWordWrap(True)
        data_layout.addWidget(data_hint)
        data_layout.addWidget(self.table,stretch=1)
        log_group = QtWidgets.QGroupBox('Registro de eventos')
        log_group.setCheckable(True)
        log_group.setChecked(False)
        log_layout = QtWidgets.QVBoxLayout(log_group)
        self.log.setMaximumHeight(110)
        log_layout.addWidget(self.log)
        data_layout.addWidget(log_group)
        self.data_ribbon_page = self._scroll_panel(data_page)
        self._add_ribbon_page(
            'Datos y registro', self.data_ribbon_page,
            'Tabla de la sesión y mensajes del sistema.',
        )
        outer.addWidget(monitor, 1)
        self.connect_laser.clicked.connect(self._connect_lsv)
        self.connect_trigger.clicked.connect(self._connect_trigger)
        self.refresh.clicked.connect(self._populate_ports)
        self.check_trigger.clicked.connect(self._check_arduino)
        self.manual_d12_high.clicked.connect(lambda: self._manual_trigger_output(12, True))
        self.manual_d12_low.clicked.connect(lambda: self._manual_trigger_output(12, False))
        self.manual_d10_high.clicked.connect(lambda: self._manual_trigger_output(10, True))
        self.manual_d10_low.clicked.connect(lambda: self._manual_trigger_output(10, False))
        self.manual_buzzer_button.clicked.connect(self._manual_trigger_beep)
        self.manual_trigger_pulse_btn.clicked.connect(self._manual_trigger_pulse)
        self.manual_reset_trigger.clicked.connect(self._reset_trigger_outputs)
        self.aux_output_high.clicked.connect(lambda: self._manual_aux_output(True))
        self.aux_output_low.clicked.connect(lambda: self._manual_aux_output(False))
        self.aux_output_pulse.clicked.connect(self._manual_aux_pulse)
        self.read_laser_settings.clicked.connect(self._read_lsv_settings)
        self.apply_laser_settings.clicked.connect(self._apply_lsv_settings)
        self.save_laser_flash.clicked.connect(self._save_lsv_flash)
        self.laser_unit.currentIndexChanged.connect(self._update_laser_unit_labels)
        self.laser_length_trigger.currentIndexChanged.connect(self._update_laser_length_hint)
        self.laser_length_trigger.currentIndexChanged.connect(
            self._update_experimental_trigger_calibration_label
        )
        self.laser_sampling_mode.currentIndexChanged.connect(self._update_sampling_mode)
        self.laser_sample_frequency.valueChanged.connect(self._update_sampling_mode)
        self.laser_sample_frequency.valueChanged.connect(self.laser_sample_slider.setValue)
        self.laser_sample_slider.valueChanged.connect(self.laser_sample_frequency.setValue)
        self.reader_baudrate.currentIndexChanged.connect(self._update_sampling_mode)
        for signal in (self.laser_unit.currentIndexChanged, self.laser_zero_zone.toggled,
                       self.laser_zero_limit.valueChanged, self.laser_average.valueChanged,
                       self.laser_hold.toggled, self.laser_hold_time.valueChanged,
                       self.laser_track_delay.valueChanged,
                       self.laser_length_trigger.currentIndexChanged,
                       self.laser_length_offset.valueChanged,
                       self.laser_length_interpolation.currentIndexChanged,
                       self.laser_last_complete.toggled, self.laser_sync_outputs.toggled,
                       self.laser_ext_arm.currentIndexChanged,
                       self.laser_ext_logic.currentIndexChanged,
                       self.laser_ext_mode.currentIndexChanged,
                       self.laser_ext_pol1.currentIndexChanged,
                       self.laser_ext_pol2.currentIndexChanged):
            signal.connect(self._mark_lsv_settings_dirty)
        self.start_btn.clicked.connect(self._start)
        self.stop_btn.clicked.connect(self._stop)
        self.lsv_indicator.clicked.connect(self._connect_lsv)
        self.trigger_indicator.clicked.connect(self._connect_trigger)
        self.counter_indicator.clicked.connect(self._toggle_philips_counter)
        self.export_btn.clicked.connect(self._export)
        self.select_folder.clicked.connect(self._choose_folder)
        self.mode_combo.currentIndexChanged.connect(self._update_measurement_mode)
        self.mode_combo.currentIndexChanged.connect(self._update_trigger_pulse_controls)
        self.duration.valueChanged.connect(self._update_trigger_pulse_controls)
        self.duration.valueChanged.connect(self._update_connection_mode)
        self.duration_unit.currentIndexChanged.connect(self._change_duration_unit)
        self.trigger_pulse_mode.currentIndexChanged.connect(
            self._update_trigger_pulse_controls
        )
        self.trigger_pulse_mode.currentIndexChanged.connect(self._update_connection_mode)
        self.trigger_pulse_mode.currentIndexChanged.connect(self._reveal_two_pulse_interval)
        for output_checkbox in (self.trigger_measure_d12, self.trigger_measure_d10,
                                self.trigger_measure_aux):
            output_checkbox.toggled.connect(self._schedule_settings_save)
            output_checkbox.toggled.connect(self._update_trigger_pulse_controls)
            output_checkbox.toggled.connect(self._update_trigger_buzzer_controls)
            output_checkbox.toggled.connect(self._update_connection_mode)
            output_checkbox.toggled.connect(
                self._update_experimental_trigger_calibration_label
            )
        self.aux_output_pin.currentIndexChanged.connect(self._schedule_settings_save)
        self.aux_output_pin.currentIndexChanged.connect(self._update_trigger_aux_selection_label)
        self.aux_output_pin.currentIndexChanged.connect(self._update_trigger_pulse_controls)
        self.aux_output_pin.currentIndexChanged.connect(self._update_connection_mode)
        self.aux_output_pin.currentIndexChanged.connect(
            self._update_experimental_trigger_calibration_label
        )
        self.aux_output_duration.valueChanged.connect(self._schedule_settings_save)
        self.trigger_auto_on_start.toggled.connect(self._update_trigger_pulse_controls)
        self.trigger_auto_on_start.toggled.connect(self._update_connection_mode)
        self.manual_trigger_starts_measurement.toggled.connect(
            self._update_manual_trigger_pulse_label
        )
        self.manual_trigger_starts_measurement.toggled.connect(self._update_connection_mode)
        self.calibrate_btn.clicked.connect(self._calibrate_live)
        self.correct_btn.clicked.connect(self._apply_correction)
        self.reset_btn.clicked.connect(self._reset_session)
        self.full_chart_btn.clicked.connect(self._open_full_chart)
        self.trigger_buzzer_on_complete.toggled.connect(self._update_trigger_buzzer_controls)
        self._update_trigger_pulse_controls()
        self._update_measurement_mode()
        self._update_laser_unit_labels()
        self._update_laser_length_hint()
        self._update_sampling_mode()
        self._update_connection_mode()
        if (self.laser_sampling_mode.currentData() != 'fast'
                or self.laser_unit.currentData() != 0
                or self.laser_length_offset.value() != 0
                or self.laser_length_interpolation.currentData() != 0
                or self.laser_sync_outputs.isChecked()
                or self.laser_average.value() != 1
                or self.laser_zero_zone.isChecked()
                or self.laser_hold.isChecked()
                or self.laser_track_delay.value() != 0):
            self.laser_advanced_toggle.setChecked(True)
        if (self.counter_trigger_mode.currentData()
                or self.counter_output_mode.currentData() != 0):
            self.counter_advanced_toggle.setChecked(True)
        self.counter_function.currentIndexChanged.connect(self._update_comparison_controls)
        self.dark_toggle.toggled.connect(self._set_dark_mode)
        self._apply_theme(False)

    @staticmethod
    def _metric(layout, caption, initial_value, row, column, *, clickable=False,
                column_span=1):
        panel = QtWidgets.QPushButton() if clickable else QtWidgets.QFrame()
        panel.setObjectName('metricCard')
        content = QtWidgets.QVBoxLayout(panel)
        content.setContentsMargins(6, 4, 6, 4)
        content.setSpacing(2)
        title = QtWidgets.QLabel(caption)
        title.setObjectName('metricCaption')
        title.setWordWrap(True)
        value = QtWidgets.QLabel(initial_value)
        value.setObjectName('metricValue')
        value.setWordWrap(True)
        value.setMinimumWidth(0)
        if clickable:
            content.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetMinimumSize)
            panel.setSizePolicy(
                QtWidgets.QSizePolicy.Policy.Preferred,
                QtWidgets.QSizePolicy.Policy.Preferred,
            )
            for label in (title, value):
                label.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        content.addWidget(title)
        content.addWidget(value)
        layout.addWidget(panel, row, column, 1, column_span)
        return value

    def _show_velocity_unit_menu(self):
        card = self.metric_velocity.parentWidget()
        menu = QtWidgets.QMenu(card)
        units = {}
        for unit in self._velocity_display_factors:
            marker = '✓  ' if unit == self._velocity_display_unit else '     '
            action = menu.addAction(f'{marker}{unit}')
            units[action] = unit
        selected = menu.exec(card.mapToGlobal(card.rect().bottomLeft()))
        if selected in units:
            self._velocity_display_unit = units[selected]
            self._set_display_velocity(self._display_velocity_m_min)
            self._schedule_settings_save()
        menu.deleteLater()

    def _set_display_velocity(self, velocity_m_min=None):
        self._display_velocity_m_min = velocity_m_min
        unit = self._velocity_display_unit
        reading = ('—' if velocity_m_min is None
                   else f'{velocity_m_min * self._velocity_display_factors[unit]:.3f}')
        self.metric_velocity.setText(f'{reading} {unit}')

    @staticmethod
    def _scroll_panel(widget):
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setWidget(widget)
        return scroll

    @staticmethod
    def _collapsible_section(title, expanded=False):
        section = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(section)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(4)
        toggle = QtWidgets.QToolButton()
        toggle.setObjectName('advancedSectionToggle')
        toggle.setText(title)
        toggle.setCheckable(True)
        toggle.setChecked(bool(expanded))
        toggle.setToolButtonStyle(
            QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        toggle.setArrowType(
            QtCore.Qt.ArrowType.DownArrow if expanded else QtCore.Qt.ArrowType.RightArrow
        )
        content = QtWidgets.QWidget()
        content.setObjectName('advancedSectionContent')
        content.setVisible(bool(expanded))
        toggle.toggled.connect(content.setVisible)
        toggle.toggled.connect(
            lambda checked, button=toggle: button.setArrowType(
                QtCore.Qt.ArrowType.DownArrow if checked else QtCore.Qt.ArrowType.RightArrow
            )
        )
        layout.addWidget(toggle)
        layout.addWidget(content)
        return section, toggle, content

    def _add_ribbon_page(self, title, page, hint):
        index = self.ribbon_stack.addWidget(page)
        button = QtWidgets.QPushButton(title)
        button.setObjectName('ribbonCategory')
        button.setCheckable(True)
        button.setAutoDefault(False)
        button.setToolTip(hint)
        button.clicked.connect(lambda _checked=False, page_index=index:
                               self._toggle_ribbon_page(page_index))
        self.ribbon_buttons.append(button)
        self.ribbon_bar.addWidget(button)
        return button

    def _toggle_ribbon_page(self, index):
        if self.ribbon_stack.isVisible() and self.ribbon_stack.currentIndex() == index:
            self.ribbon_stack.setMinimumHeight(0)
            self.ribbon_stack.hide()
            self.ribbon_buttons[index].setChecked(False)
            self._refresh_window_layout()
            return
        self.ribbon_stack.setMinimumHeight(210)
        self.ribbon_stack.setCurrentIndex(index)
        self.ribbon_stack.show()
        for page_index, button in enumerate(self.ribbon_buttons):
            button.setChecked(page_index == index)
        self._refresh_window_layout()
        if index in (0, 1):
            page = self.ribbon_stack.widget(index)
            target = self.connect_laser if index == 0 else self.acquisition_advanced_toggle
            if isinstance(page, QtWidgets.QScrollArea):
                QtCore.QTimer.singleShot(
                    0, lambda scroll_page=page, focus_widget=target:
                    scroll_page.ensureWidgetVisible(focus_widget, 0, 0)
                )

    def _show_ribbon_page(self, index):
        if not self.ribbon_stack.isVisible() or self.ribbon_stack.currentIndex() != index:
            self._toggle_ribbon_page(index)
        self.ribbon_buttons[index].setFocus()

    def _refresh_window_layout(self):
        self.ribbon.layout().invalidate()
        self.ribbon.layout().activate()
        if self.centralWidget() and self.centralWidget().layout():
            self.centralWidget().layout().invalidate()
            self.centralWidget().layout().activate()
        self.updateGeometry()

    def _duration_seconds(self):
        return self.duration.value() / self._duration_scale

    def _change_duration_unit(self, _index):
        seconds = self._duration_seconds()
        self._duration_scale = self.duration_unit.currentData()
        scale = self._duration_scale
        with QtCore.QSignalBlocker(self.duration):
            self.duration.setDecimals(0 if scale == 1000 else 3)
            self.duration.setRange(0.5 * scale, 3600 * scale)
            self.duration.setSingleStep(1 if scale == 1000 else 0.1)
            self.duration.setValue(seconds * scale)

    def _update_measurement_mode(self):
        by_time = self.mode_combo.currentData() == 'time'
        acquisition_busy = any(
            worker is not None and worker.isRunning()
            for worker in (self.worker, self.comparison_worker, self.calibration_worker)
        )
        self.duration.setVisible(by_time)
        self.duration_editor.setVisible(by_time)
        self.duration_label.setVisible(by_time)
        self.duration.setEnabled(by_time and not acquisition_busy)
        self.duration_unit.setEnabled(by_time and not acquisition_busy)
        self.quantity_target.setVisible(not by_time)
        self.quantity_label.setVisible(not by_time)
        self.quantity_target.setEnabled(not by_time and not acquisition_busy)
        self.mode_combo.setEnabled(not acquisition_busy)
        self.remaining_card.setVisible(by_time)
        if not by_time and self._remaining_deadline is None:
            self.remaining_value.setText('—')

    def _receive_measurement_deadline(self, deadline):
        if self.mode_combo.currentData() != 'time':
            return
        deadline = float(deadline)
        if deadline <= 0:
            self._remaining_deadline = time.monotonic()
            self._update_remaining_display()
            return
        self._remaining_deadline = deadline
        self.remaining_timer.start()
        self._update_remaining_display()

    def _receive_stage_progress(self, progress):
        unit = self.stage_unit.currentData()
        unit_label = self.stage_unit.currentText()
        diameter_mm = self.comparison_view.roller_diameter_mm.text().strip()
        encoder_marks = self.comparison_view.encoder_marks.text().strip()
        try:
            reading = m_min_to_stage_value(
                float(progress['reading_m_min']), unit, diameter_mm, encoder_marks,
            )
            target = m_min_to_stage_value(
                float(progress['target_m_min']), unit, diameter_mm, encoder_marks,
            )
        except (KeyError, TypeError, ValueError):
            reading = float(progress['reading_m_min'])
            target = float(progress['target_m_min'])
            unit_label = 'm/min'

        stage_number = int(progress['stage'])
        stage_count = int(progress['stage_count'])
        tolerance = float(progress['tolerance_percent'])
        in_margin = bool(progress['in_margin'])
        phase = str(progress.get('phase', 'waiting'))
        required = float(progress['stable_required_s'])
        elapsed = float(progress['stable_elapsed_s'])
        remaining = float(progress['stable_remaining_s'])
        if phase == 'ready':
            state = 'inside'
            margin_text = 'DENTRO DEL MARGEN · estable; iniciando medición'
            stabilizer_text = 'Estabilizador completo.'
        elif in_margin:
            state = 'stabilizing'
            margin_text = 'DENTRO DEL MARGEN · estabilizando'
            stabilizer_text = (
                f'Estabilizador: {remaining:.1f} s restantes '
                f'({elapsed:.1f}/{required:.1f} s estables).'
            )
        else:
            state = 'outside'
            margin_text = 'FUERA DEL MARGEN'
            stabilizer_text = (
                'Estabilizador en 0.0 s; se reinicia al entrar al margen.'
            )

        self.stage_progress_value.setText(
            f'Etapa {stage_number} de {stage_count} · {margin_text}\n'
            f'Lectura: {reading:.3f} {unit_label} · objetivo: '
            f'{target:.3f} {unit_label} (±{tolerance:g} %)\n{stabilizer_text}'
        )
        self.stage_progress_card.setProperty('stageState', state)
        self._apply_stage_progress_style()
        self.stage_progress_card.style().unpolish(self.stage_progress_card)
        self.stage_progress_card.style().polish(self.stage_progress_card)
        self.stage_progress_card.setVisible(self.stage_mode.isChecked())

    def _update_remaining_display(self):
        if self._remaining_deadline is None:
            return
        remaining = max(0.0, self._remaining_deadline - time.monotonic())
        self.remaining_value.setText(format_remaining_time(remaining))
        if remaining <= 0:
            self.remaining_timer.stop()

    def _open_full_chart(self):
        if self.full_chart_dialog is None:
            dialog = FullChartDialog(self)
            dialog.destroyed.connect(lambda *_: setattr(self, 'full_chart_dialog', None))
            self.full_chart_dialog = dialog
        dialog = self.full_chart_dialog
        dialog.set_data(self.rows, self.chart.dark_mode)
        dialog.showMaximized()
        dialog.raise_()
        dialog.activateWindow()

    @staticmethod
    def _required_stream_baudrate(frequency_hz):
        # Minimum rates from the Polytec table for 8 data bytes (VELO + CURRLEN).
        if frequency_hz <= 64: return 9600
        if frequency_hz <= 128: return 19200
        if frequency_hz <= 256: return 38400
        if frequency_hz <= 512: return 115200
        return 230400

    def _update_sampling_mode(self, *_args):
        fast = self.laser_sampling_mode.currentData() == 'fast'
        self.laser_sample_frequency.setEnabled(fast)
        self.laser_sample_slider.setEnabled(fast)
        self.sampleperiod.setEnabled(not fast)
        requested = self.laser_sample_frequency.value()
        if requested < 4:
            effective = requested
            text = f'Frecuencia solicitada: {effective} Hz · consulta individual Fast.'
        else:
            divisor = max(1, min(255, round(1024 / requested)))
            effective = 1024 / divisor
            minimum_baud = self._required_stream_baudrate(effective)
            if self.connection.currentText() == 'RS232':
                baud = int(self.reader_baudrate.currentData() or LASER_BAUDRATE)
                if baud < minimum_baud:
                    text = f'Frecuencia efectiva: {effective:.3f} Hz · requiere al menos {minimum_baud} baudios; puerto configurado a {baud}.'
                else:
                    text = f'Frecuencia efectiva: {effective:.3f} Hz · SA divisor {divisor} · mínimo {minimum_baud} baudios.'
            else:
                text = f'Frecuencia efectiva: {effective:.3f} Hz · SA divisor {divisor} · TCP.'
        self.laser_sample_rate_hint.setText(text if fast else 'Slow usa consultas individuales; selecciona intervalo entre 0.5 y 5 s.')

    def _update_connection_fields(self):
        lsv_connected = self.laser.connected
        running = self.worker is not None and self.worker.isRunning()
        comparing = self.comparison_worker is not None and self.comparison_worker.isRunning()
        editable = not lsv_connected and not running and not comparing
        serial_mode = self.connection.currentText() == 'RS232'
        self.connection.setEnabled(editable)
        self.reader_port.setEnabled(editable and serial_mode)
        self.reader_baudrate.setEnabled(editable and serial_mode)
        self.host.setEnabled(editable and not serial_mode)
        self.tcpport.setEnabled(editable and not serial_mode)
        self.lsv_connection_form.setRowVisible(self.reader_port, serial_mode)
        self.lsv_connection_form.setRowVisible(self.host, not serial_mode)
        self.lsv_connection_form.setRowVisible(self.tcpport, not serial_mode)

    def _update_trigger_timing_estimate(self, *_args):
        repetitions = int(self.trigger_timing_repetitions.currentData() or 3)
        total_s = self.trigger_timing_target.value() * (repetitions + 1)
        if total_s >= 60:
            estimate = f'{total_s / 60:.1f} min'
        else:
            estimate = f'{total_s:.0f} s'
        self.trigger_timing_estimate.setText(
            f"Se enviarán {repetitions + 1} pulsos; duración aproximada: {estimate}. "
            'Se requieren D12 y/o D10/D7 auxiliar seleccionados arriba.'
        )

    def _apply_experimental_trigger_timing_correction(self, checked):
        result = self.experimental_trigger_calibration
        if checked and result and result.get('passed'):
            self.experimental_trigger_duration_factor = float(
                result['duration_factor']
            )
        else:
            self.experimental_trigger_duration_factor = 1.0
        self._update_experimental_trigger_calibration_label()
        self._update_connection_mode()

    def _update_experimental_trigger_calibration_label(self, *_args):
        result = self.experimental_trigger_calibration
        if not result:
            if (self.trigger_timing_calibration_worker is None
                    or not self.trigger_timing_calibration_worker.isRunning()):
                self.trigger_timing_result.setText(
                    'Sin calibración para la conexión actual. '
                    'La duración original del TTL permanece sin cambios.'
                )
            return
        minimum = min(result['observations_s'])
        maximum = max(result['observations_s'])
        status = 'VERIFICADA' if result['passed'] else 'NO VERIFICADA'
        text = (
            f"{status} · {result['repetitions']} referencias: "
            f"{minimum:.6f}–{maximum:.6f} s.\n"
            f"Ancho TTL calculado: {result['corrected_width_us'] / 1_000_000:.6f} s "
            f"(factor × {result['duration_factor']:.9f}).\n"
            f"Verificación: {result['verified_s']:.6f} s; "
            f"error {result['verification_error_ms']:+.3f} ms "
            f"(tolerancia ±{result['tolerance_ms']:.1f} ms)."
        )
        if result['passed'] and self.trigger_timing_apply.isChecked():
            if self._experimental_trigger_factor_for_current_setup() != 1.0:
                text += (
                    f"\n\nCorrección activa solo en esta sesión: ancho TTL × "
                    f"{result['duration_factor']:.9f}."
                )
            else:
                text += (
                    '\n\nEl ajuste está en espera: fuente externa o salidas al medir '
                    'distintas de las usadas para calibrar.'
                )
        self.trigger_timing_result.setText(text)

    def _experimental_trigger_factor_for_current_setup(self):
        result = self.experimental_trigger_calibration
        if (not self.trigger_timing_apply.isChecked() or not result
                or not result.get('passed')
                or self.laser_length_trigger.currentData() != 1
                or self._selected_trigger_outputs() != result.get('outputs')):
            return 1.0
        return float(result['duration_factor'])

    def _clear_experimental_trigger_timing_correction(self):
        self.experimental_trigger_calibration = None
        self.experimental_trigger_duration_factor = 1.0
        if hasattr(self, 'trigger_timing_result'):
            self.trigger_timing_result.setText(
                'Sin calibración para la conexión actual. '
                'La duración original del TTL permanece sin cambios.'
            )
        self._update_connection_mode()

    def _start_trigger_timing_calibration(self):
        if any(worker is not None and worker.isRunning() for worker in (
            self.worker, self.comparison_worker, self.calibration_worker,
            self.trigger_timing_calibration_worker,
        )):
            self._note('Finaliza los procesos activos antes de calibrar el tiempo TTL.')
            return
        if not self.laser.connected:
            self._note('Conecta el LSV antes de calibrar el tiempo TTL.')
            return
        if not self.trigger.connected or self.trigger.mode != 'v1':
            self._note('Conecta un Arduino TTL V1 reconocido antes de calibrar.')
            return
        selected_outputs = self._selected_trigger_outputs()
        if not selected_outputs:
            self._note('Marca al menos una salida en “Salidas al medir”.')
            return

        target_s = float(self.trigger_timing_target.value())
        repetitions = int(self.trigger_timing_repetitions.currentData() or 3)
        estimated_s = target_s * (repetitions + 1)
        answer = QtWidgets.QMessageBox.warning(
            self,
            'Calibración experimental de TTL',
            f'Se enviarán {repetitions + 1} pulsos mantenidos de aproximadamente '
            f'{target_s:g} s por {" + ".join(selected_outputs)}. '
            f'La prueba puede tardar {estimated_s / 60:.1f} min.\n\n'
            'El LSV debe estar configurado en trigger externo y el equipo conectado '
            'en un estado seguro. Esto no inicia ni guarda una medición. '
            '¿Continuar?',
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return

        self.experimental_trigger_calibration = None
        self.experimental_trigger_duration_factor = 1.0
        self.trigger_timing_result.setText('Preparando flujo de muestras del LSV…')
        outputs = {
            'd12': self.trigger_measure_d12.isChecked(),
            'd10': self.trigger_measure_d10.isChecked(),
            'aux_pin': self._selected_aux_trigger_pin(),
        }
        worker = TriggerTimingCalibrationWorker(
            self.laser,
            self.trigger,
            target_s=target_s,
            repetitions=repetitions,
            outputs=outputs,
            parent=self,
        )
        self.trigger_timing_calibration_worker = worker
        worker.progress.connect(self.trigger_timing_result.setText)
        worker.completed.connect(self._trigger_timing_calibration_complete)
        worker.error.connect(self._trigger_timing_calibration_error)
        worker.finished.connect(self._trigger_timing_calibration_finished)
        self.trigger_timing_calibrate_btn.setEnabled(False)
        self.trigger_timing_cancel_btn.setVisible(True)
        self.trigger_timing_cancel_btn.setEnabled(True)
        self.trigger_timing_result.setText(
            f'Calibrando {" + ".join(selected_outputs)} con el LSV; '
            'no se guardan muestras de medición.'
        )
        self._stop_lsv_preview()
        worker.start()
        self._update_connection_mode()
        self._update_comparison_controls()

    def _cancel_trigger_timing_calibration(self):
        worker = self.trigger_timing_calibration_worker
        if worker is None or not worker.isRunning():
            return
        self.trigger_timing_cancel_btn.setEnabled(False)
        self.trigger_timing_result.setText(
            'Cancelando: se enviará RESET para apagar las salidas TTL…'
        )
        worker.request_cancel()

    def _trigger_timing_calibration_complete(self, result):
        self.experimental_trigger_calibration = dict(result)
        self._update_experimental_trigger_calibration_label()
        if result['passed'] and self.trigger_timing_apply.isChecked():
            self._apply_experimental_trigger_timing_correction(True)
            self._note(
                f"Calibración TTL verificada. Factor experimental ×"
                f"{self.experimental_trigger_duration_factor:.9f} activo solo en esta sesión."
            )
        else:
            self.experimental_trigger_duration_factor = 1.0
            self._note(
                'Calibración TTL terminada; la verificación quedó fuera de tolerancia. '
                'No se aplicó ningún ajuste.' if not result['passed'] else
                'Calibración TTL verificada; se mostró el resultado sin aplicar el factor.'
            )

    def _trigger_timing_calibration_error(self, message):
        self.experimental_trigger_calibration = None
        self.experimental_trigger_duration_factor = 1.0
        self.trigger_timing_result.setText(
            f'No se aplicó corrección. {message}'
        )
        self._note(f'Calibración experimental TTL: {message}')

    def _trigger_timing_calibration_finished(self):
        self.trigger_timing_calibrate_btn.setEnabled(True)
        self.trigger_timing_cancel_btn.setEnabled(False)
        self.trigger_timing_cancel_btn.setVisible(False)
        self._update_connection_mode()
        self._update_comparison_controls()
        self._start_lsv_preview()

    def _calibrate_live(self):
        if (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning()):
            QtWidgets.QMessageBox.information(
                self, 'Calibración',
                'Espera a que termine la calibración experimental del trigger.'
            )
            return
        if self.worker and self.worker.isRunning():
            QtWidgets.QMessageBox.information(self, 'Calibración', 'Finaliza la medición antes de calibrar.')
            return
        if not self.laser.connected:
            QtWidgets.QMessageBox.warning(self, 'Calibración', 'Conecta el LSV antes de iniciar la calibración.')
            return
        self.calibrate_btn.setEnabled(False)
        self.correct_btn.setEnabled(False)
        self.connect_laser.setEnabled(False)
        self.read_laser_settings.setEnabled(False)
        self.apply_laser_settings.setEnabled(False)
        self.save_laser_flash.setEnabled(False)
        self.calibration_result.setText('Tomando lectura 1 de 100…')
        self.calibration_worker = CalibrationWorker(self.laser, self.reference_counter.value(), self)
        self.calibration_worker.progress.connect(
            lambda count: self.calibration_result.setText(f'Tomando lectura {count} de 100…'))
        self.calibration_worker.completed.connect(self._calibration_complete)
        self.calibration_worker.error.connect(self._calibration_error)
        self.calibration_worker.finished.connect(self._calibration_finished)
        self._stop_lsv_preview()
        self.calibration_worker.start()
        self._update_connection_mode()
        self._update_comparison_controls()

    def _calibration_finished(self):
        self._update_connection_mode()
        self._start_lsv_preview()

    def _calibration_complete(self, result):
        self.pending_calibration_factor = result['factor']
        self.last_calibration = dict(result)
        self.calibration_result.setText(
            f"Promedio (100): {result['average']:.3f} m/min\n"
            f"Contador: {result['reference']:.3f} m/min · Diferencia: {result['difference_percent']:+.2f}%\n"
            f"Factor calculado: {result['factor']:.6f}")
        self.correct_btn.setEnabled(True)
        self._note('Calibración lista. Revisa el promedio y pulsa Corregir medición para aplicar el factor.')

    def _calibration_error(self, message):
        self.calibration_result.setText('No se completó la calibración: ' + message)
        self._note('Error de calibración: ' + message)

    def _apply_correction(self):
        if self.pending_calibration_factor is None:
            return
        self.calibration_factor = self.pending_calibration_factor
        self.correct_btn.setEnabled(False)
        self.calibration_result.setText(
            self.calibration_result.text() + '\nCorrección aplicada a las próximas mediciones.')
        self._note(f'Corrección aplicada: factor {self.calibration_factor:.6f}')

    def _reset_session(self):
        if self.worker and self.worker.isRunning():
            self.reset_pending = True
            self._stop()
            return
        if self.rows and not self.data_exported:
            answer = QtWidgets.QMessageBox.question(
                self, 'Reiniciar medición',
                'Se limpiará la vista actual. El respaldo JSONL se conserva. ¿Continuar?',
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No)
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        self.rows = []
        self.final_lengths = []
        self.counter_rows = []
        self.attempts = []
        self.table.setRowCount(0)
        self.quick_table.setRowCount(0)
        self.chart.set_rows([])
        if self.full_chart_dialog is not None:
            self.full_chart_dialog.set_data([], self.chart.dark_mode)
        self.metric_samples.setText('0')
        self._set_display_velocity()
        self.metric_distance.setText('— m')
        self.metric_cycle.setText('—')
        self.remaining_timer.stop()
        self._remaining_deadline = None
        self.remaining_value.setText('—')
        self.data_exported = True
        self._note('Vista de medición reiniciada; el respaldo JSONL se conserva.')

    def _load_settings(self):
        cfg=self.cfg
        self.reader_port.setCurrentText(str(cfg.get('reader_port', 'COM5')))
        configured_trigger_port = str(cfg.get('trigger_port', 'COM6'))
        if (getattr(self, '_arduino_port_hint', None)
                and configured_trigger_port not in getattr(self, '_arduino_ports', set())):
            configured_trigger_port = self._arduino_port_hint
        self.trigger_port.setCurrentText(configured_trigger_port)
        self.host.setText(str(cfg.get('lsv_host')))
        self.tcpport.setValue(int(cfg.get('lsv_port')))
        self.divisor.setValue(int(cfg.get('lsv_daq_divisor')))
        self.connection.setCurrentText(str(cfg.get('lsv_connection')))
        mode_index = self.mode_combo.findData(str(cfg.get('measurement_mode', 'time')))
        if mode_index >= 0:
            self.mode_combo.setCurrentIndex(mode_index)
        self.duration.setValue(float(cfg.get('duration_target_s', 20.0)))
        self.duration_unit.setCurrentIndex(1 if cfg.get('duration_target_unit') == 'ms' else 0)
        self.cycles.setValue(int(cfg.get('acquisition_cycles', 1)))
        self.pause.setValue(float(cfg.get('acquisition_pause_s', 3.0)))
        self.stage_mode.setChecked(bool(cfg.get('acquisition_stage_mode', False)))
        reference_index = self.stage_reference.findData(
            str(cfg.get('acquisition_stage_reference', 'lsv'))
        )
        if reference_index >= 0:
            self.stage_reference.setCurrentIndex(reference_index)
        stage_unit_index = self.stage_unit.findData(
            str(cfg.get('acquisition_stage_unit', 'm_min'))
        )
        if stage_unit_index >= 0:
            self.stage_unit.setCurrentIndex(stage_unit_index)
        for stage in cfg.get('acquisition_stages', []):
            try:
                self._add_acquisition_stage(
                    float(stage['target_m_min']),
                    float(stage.get('tolerance_percent', 1.0)),
                )
            except (KeyError, TypeError, ValueError):
                continue
        self.quantity_target.setValue(int(cfg.get('quantity_target', 100)))
        self.sampleperiod.setValue(float(cfg.get('sample_period_s', 0.5)))
        self.offset.setValue(float(cfg.get('time_offset_s', 0.0)))
        self.reference_counter.setValue(float(cfg.get('reference_counter_m_min', 1200.0)))
        unit_index = self.comparison_view.counter_display_unit.findData(
            str(cfg.get('comparison_display_unit', 'Hz'))
        )
        if unit_index >= 0:
            self.comparison_view.counter_display_unit.setCurrentIndex(unit_index)
        source_index = self.comparison_view.linear_source.findData(
            str(cfg.get('comparison_linear_source', 'FREQ A'))
        )
        if source_index >= 0:
            self.comparison_view.linear_source.setCurrentIndex(source_index)
        self.comparison_view.roller_diameter_mm.setText(
            str(cfg.get('comparison_roller_diameter_mm', '400.026'))
        )
        self.comparison_view.encoder_marks.setText(
            str(cfg.get('comparison_encoder_marks_per_revolution', ''))
        )
        self.comparison_view.size_selector.setCurrentText(
            str(cfg.get('comparison_window_size', 'Mediano'))
        )
        self.trigger_pulse_width.setValue(max(
            int(cfg.get('trigger_d12_us', 0)), int(cfg.get('trigger_d10_us', 0))
        ) / 1_000_000)
        saved_pulse_mode = str(cfg.get('trigger_pulse_mode', 'hold'))
        saved_pulse_mode = {'sequential': 'two_pulses', 'simultaneous': 'hold'}.get(
            saved_pulse_mode, saved_pulse_mode,
        )
        pulse_mode_index = self.trigger_pulse_mode.findData(
            saved_pulse_mode
        )
        if pulse_mode_index >= 0:
            self.trigger_pulse_mode.setCurrentIndex(pulse_mode_index)
        legacy_channels = str(cfg.get('trigger_channel_selection', 'both'))
        self.trigger_measure_d12.setChecked(bool(cfg.get(
            'trigger_measure_d12', legacy_channels in ('both', 'd12')
        )))
        self.trigger_measure_d10.setChecked(bool(cfg.get(
            'trigger_measure_d10', legacy_channels in ('both', 'd10')
        )))
        self.trigger_measure_aux.setChecked(bool(cfg.get(
            'trigger_measure_aux', legacy_channels == 'd7'
        )))
        self._update_trigger_aux_selection_label()
        self.trigger_delay_us.setValue(int(cfg.get('trigger_delay_us', 0)) / 1_000_000)
        self.trigger_auto_on_start.setChecked(
            bool(cfg.get('trigger_auto_on_measurement_start', False))
        )
        self.manual_trigger_starts_measurement.setChecked(
            bool(cfg.get('trigger_manual_pulse_starts_measurement', False))
        )
        self.trigger_buzzer_on_complete.setChecked(
            bool(cfg.get('trigger_buzzer_on_complete', False))
        )
        self.trigger_buzzer_duration.setValue(
            int(cfg.get('trigger_buzzer_duration_us', 5000)) / 1_000_000
        )
        self.manual_buzzer_duration.setValue(
            int(cfg.get('manual_buzzer_duration_us', 250000)) / 1_000_000
        )
        aux_pin_index = self.aux_output_pin.findData(int(cfg.get('aux_output_pin', 7)))
        if aux_pin_index >= 0:
            self.aux_output_pin.setCurrentIndex(aux_pin_index)
        self.aux_output_duration.setValue(float(cfg.get('aux_output_duration_s', 1.0)))
        unit_index = self.laser_unit.findData(int(cfg.get('laser_base_unit', 0)))
        if unit_index >= 0:
            self.laser_unit.setCurrentIndex(unit_index)
        self.laser_zero_zone.setChecked(bool(cfg.get('laser_zero_zone_enabled', False)))
        self.laser_zero_limit.setValue(float(cfg.get('laser_zero_velocity_limit', 0.0)))
        self.laser_average.setValue(int(cfg.get('laser_average_samples', 1)))
        self.laser_hold.setChecked(bool(cfg.get('laser_hold_velocity', False)))
        self.laser_hold_time.setValue(int(cfg.get('laser_hold_time_ms', 100)))
        self.laser_track_delay.setValue(int(cfg.get('laser_track_delay_ms', 0)))
        self.laser_sampling_mode.setCurrentIndex(
            max(0, self.laser_sampling_mode.findData(str(cfg.get('laser_sampling_mode', 'fast')))))
        self.laser_sample_frequency.setValue(int(cfg.get('laser_sample_frequency_hz', 64)))
        baud_index = self.reader_baudrate.findData(int(cfg.get('laser_serial_baudrate', 9600)))
        if baud_index >= 0:
            self.reader_baudrate.setCurrentIndex(baud_index)
        self.laser_length_offset.setValue(float(cfg.get('laser_length_offset', 0.0)))
        self.laser_length_interpolation.setCurrentIndex(
            max(0, self.laser_length_interpolation.findData(int(cfg.get('laser_length_interpolation', 0)))))
        self.laser_last_complete.setChecked(bool(cfg.get('laser_last_complete_length', False)))
        self.laser_sync_outputs.setChecked(bool(cfg.get('laser_sync_outputs', False)))
        for widget, key, default in (
            (self.laser_ext_arm, 'laser_external_arm', 0),
            (self.laser_ext_logic, 'laser_external_logic', 0),
            (self.laser_ext_mode, 'laser_external_mode', 1),
            (self.laser_ext_pol1, 'laser_external_pol1', 1),
            (self.laser_ext_pol2, 'laser_external_pol2', 1),
        ):
            index = widget.findData(int(cfg.get(key, default)))
            if index >= 0:
                widget.setCurrentIndex(index)
        length_source_index = self.laser_length_trigger.findData(
            int(cfg.get('laser_length_trigger_source', 0)))
        if length_source_index >= 0:
            self.laser_length_trigger.setCurrentIndex(length_source_index)
        self.dark_toggle.blockSignals(True)
        self.dark_toggle.setChecked(bool(cfg.get('dark_mode', False)))
        self.dark_toggle.blockSignals(False)
        self._apply_theme(self.dark_toggle.isChecked())
        self._update_measurement_mode()
        self._update_laser_unit_labels()
        self._update_laser_length_hint()
        self._update_sampling_mode()
        self._set_stage_controls_enabled(self.stage_mode.isChecked())
        self.laser_settings_status.setText(
            'Ajustes locales cargados. Lee los valores del LSV o aplícalos cuando esté conectado.'
        )
        self._update_export_folder_display()

    def _save_settings(self):
        self.cfg.update({'reader_port':self.reader_port.currentText(),'trigger_port':self.trigger_port.currentText(),
                         'velocity_display_unit': self._velocity_display_unit,
                         'export_directory':str(self.cfg.get('export_directory') or ''),
                         'lsv_host':self.host.text().strip(),'lsv_port':self.tcpport.value(),
                         'lsv_connection':self.connection.currentText(),'lsv_daq_divisor':self.divisor.value(),
                         'trigger_d12_us':self._pulse_duration_microseconds(),
                         'trigger_d10_us':self._pulse_duration_microseconds(),
                         'trigger_pulse_mode':self.trigger_pulse_mode.currentData(),
                         'trigger_channel_selection':self._legacy_trigger_channel_selection(),
                         'trigger_measure_d12':self.trigger_measure_d12.isChecked(),
                         'trigger_measure_d10':self.trigger_measure_d10.isChecked(),
                         'trigger_measure_aux':self.trigger_measure_aux.isChecked(),
                         'trigger_delay_us':self._pulse_interval_microseconds(),
                         'trigger_auto_on_measurement_start':
                             self.trigger_auto_on_start.isChecked(),
                         'trigger_manual_pulse_starts_measurement':
                             self.manual_trigger_starts_measurement.isChecked(),
                         'trigger_buzzer_on_complete':self.trigger_buzzer_on_complete.isChecked(),
                         'trigger_buzzer_duration_us':self._buzzer_duration_microseconds(
                             self.trigger_buzzer_duration),
                         'manual_buzzer_duration_us':self._buzzer_duration_microseconds(
                             self.manual_buzzer_duration),
                         'aux_output_pin':self.aux_output_pin.currentData(),
                         'aux_output_duration_s':self.aux_output_duration.value(),
                         'dark_mode':self.dark_toggle.isChecked(),
                         'measurement_mode':self.mode_combo.currentData(),
                         'duration_target_s':self._duration_seconds(),
                         'duration_target_unit':self.duration_unit.currentText(),
                         'acquisition_cycles':self.cycles.value(),
                         'acquisition_pause_s':self.pause.value(),
                         'acquisition_stage_mode':self.stage_mode.isChecked(),
                         'acquisition_stage_reference':self.stage_reference.currentData(),
                         'acquisition_stage_unit':self.stage_unit.currentData(),
                         'acquisition_stages':self._acquisition_stage_values(),
                         'quantity_target':self.quantity_target.value(),
                         'sample_period_s':self.sampleperiod.value(),
                         'time_offset_s':self.offset.value(),
                         'reference_counter_m_min':self.reference_counter.value(),
                         'comparison_display_unit':self.comparison_view.counter_display_unit.currentData(),
                         'comparison_linear_source':self.comparison_view.linear_source.currentData(),
                         'comparison_roller_diameter_mm':self.comparison_view.roller_diameter_mm.text().strip(),
                         'comparison_encoder_marks_per_revolution':self.comparison_view.encoder_marks.text().strip(),
                         'comparison_window_size':self.comparison_view.size_selector.currentText(),
                         'laser_base_unit':self.laser_unit.currentData(),
                         'laser_zero_zone_enabled':self.laser_zero_zone.isChecked(),
                         'laser_zero_velocity_limit':self.laser_zero_limit.value(),
                         'laser_average_samples':self.laser_average.value(),
                         'laser_hold_velocity':self.laser_hold.isChecked(),
                         'laser_hold_time_ms':self.laser_hold_time.value(),
                         'laser_track_delay_ms':self.laser_track_delay.value(),
                         'laser_length_trigger_source':self.laser_length_trigger.currentData(),
                         'laser_sampling_mode':self.laser_sampling_mode.currentData(),
                         'laser_sample_frequency_hz':self.laser_sample_frequency.value(),
                         'laser_serial_baudrate':self.reader_baudrate.currentData(),
                         'laser_length_offset':self.laser_length_offset.value(),
                         'laser_length_interpolation':self.laser_length_interpolation.currentData(),
                         'laser_last_complete_length':self.laser_last_complete.isChecked(),
                         'laser_sync_outputs':self.laser_sync_outputs.isChecked(),
                         'laser_external_arm':self.laser_ext_arm.currentData(),
                         'laser_external_logic':self.laser_ext_logic.currentData(),
                         'laser_external_mode':self.laser_ext_mode.currentData(),
                         'laser_external_pol1':self.laser_ext_pol1.currentData(),
                         'laser_external_pol2':self.laser_ext_pol2.currentData()})
        self.cfg.save()

    def _set_dark_mode(self, enabled):
        self._apply_theme(enabled)
        self._save_settings()

    def _acquisition_stage_values(self):
        values = []
        unit = self.stage_unit.currentData()
        diameter_mm = self.comparison_view.roller_diameter_mm.text().strip()
        encoder_marks = self.comparison_view.encoder_marks.text().strip()
        for row in range(self.stage_table.rowCount()):
            target = self.stage_table.cellWidget(row, 1)
            tolerance = self.stage_table.cellWidget(row, 2)
            if target is None or tolerance is None:
                continue
            values.append({
                'target_m_min': stage_value_to_m_min(
                    target.value(), unit, diameter_mm, encoder_marks,
                ),
                'tolerance_percent': tolerance.value(),
            })
        return values

    def _add_acquisition_stage(self, target_m_min=1200.0, tolerance_percent=1.0):
        row = self.stage_table.rowCount()
        self.stage_table.insertRow(row)
        self.stage_table.setItem(row, 0, QtWidgets.QTableWidgetItem(str(row + 1)))
        target = WheelSafeDoubleSpinBox()
        target.setRange(0.001, 1000000)
        target.setDecimals(3)
        target.setSuffix(f' {self.stage_unit.currentText()}')
        target.setValue(m_min_to_stage_value(
            float(target_m_min), self.stage_unit.currentData(),
            self.comparison_view.roller_diameter_mm.text().strip(),
            self.comparison_view.encoder_marks.text().strip(),
        ))
        tolerance = WheelSafeDoubleSpinBox()
        tolerance.setRange(0, 100)
        tolerance.setDecimals(2)
        tolerance.setSuffix(' %')
        tolerance.setValue(float(tolerance_percent))
        target.valueChanged.connect(self._schedule_settings_save)
        tolerance.valueChanged.connect(self._schedule_settings_save)
        self.stage_table.setCellWidget(row, 1, target)
        self.stage_table.setCellWidget(row, 2, tolerance)
        self._schedule_settings_save()

    def _change_stage_unit(self, *_args):
        new_unit = self.stage_unit.currentData()
        old_unit = getattr(self, '_stage_table_unit', 'm_min')
        diameter_mm = self.comparison_view.roller_diameter_mm.text().strip()
        encoder_marks = self.comparison_view.encoder_marks.text().strip()
        converted = []
        try:
            if new_unit != old_unit:
                for row in range(self.stage_table.rowCount()):
                    target = self.stage_table.cellWidget(row, 1)
                    if target is None:
                        converted.append(None)
                        continue
                    speed_m_min = stage_value_to_m_min(
                        target.value(), old_unit, diameter_mm, encoder_marks,
                    )
                    converted.append(m_min_to_stage_value(
                        speed_m_min, new_unit, diameter_mm, encoder_marks,
                    ))
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, 'Unidad de etapas', str(exc))
            blocker = QtCore.QSignalBlocker(self.stage_unit)
            previous_index = self.stage_unit.findData(old_unit)
            if previous_index >= 0:
                self.stage_unit.setCurrentIndex(previous_index)
            del blocker
            return

        label = self.stage_unit.currentText()
        self.stage_table.setHorizontalHeaderItem(
            1, QtWidgets.QTableWidgetItem(f'Objetivo ({label})')
        )
        for row, value in enumerate(converted):
            target = self.stage_table.cellWidget(row, 1)
            if target is not None and value is not None:
                target.blockSignals(True)
                target.setSuffix(f' {label}')
                target.setValue(value)
                target.blockSignals(False)
        self._stage_table_unit = new_unit
        self._schedule_settings_save()

    def _remove_acquisition_stage(self):
        row = self.stage_table.currentRow()
        if row < 0 and self.stage_table.rowCount():
            row = self.stage_table.rowCount() - 1
        if row >= 0:
            self.stage_table.removeRow(row)
            for index in range(self.stage_table.rowCount()):
                item = self.stage_table.item(index, 0)
                if item is not None:
                    item.setText(str(index + 1))
            self._schedule_settings_save()

    def _set_stage_controls_enabled(self, enabled):
        running = self.worker is not None and self.worker.isRunning()
        active = bool(enabled) and not running
        self.stage_mode.setEnabled(not running)
        self.stage_reference.setEnabled(active)
        self.stage_unit.setEnabled(active)
        self.stage_table.setEnabled(active)
        self.stage_add_btn.setEnabled(active)
        self.stage_remove_btn.setEnabled(active)
        if not enabled and hasattr(self, 'stage_progress_card'):
            self.stage_progress_card.hide()
        if enabled:
            self.stage_mode_hint.setText(
                'La siguiente medición espera a que la referencia elegida alcance el objetivo '
                'de etapa y permanezca dentro del margen durante el tiempo indicado.'
            )
            self.stage_mode_hint_button.setVisible(False)
            self.pause_label.setText('Tiempo estable para aceptar')
            self.pause_label.setToolTip(
                'La lectura debe permanecer dentro del objetivo y margen de cada etapa '
                'durante este tiempo. Si sale del margen, el conteo vuelve a empezar. '
                'La espera no tiene límite máximo; Fin la cancela.'
            )
            self.pause.setToolTip(self.pause_label.toolTip())
        else:
            if hasattr(self, 'stage_progress_card'):
                self.stage_progress_card.hide()
            self.stage_mode_hint.setText(
                'La pausa entre ciclos es fija. Para esperar a que la velocidad se estabilice '
                'cerca de un objetivo, activa las etapas.'
            )
            self.stage_mode_hint_button.setVisible(True)
            self.pause_label.setText('Pausa entre ciclos')
            self.pause_label.setToolTip(
                'Espera fija entre ciclos cuando las etapas están desactivadas.'
            )
            self.pause.setToolTip(self.pause_label.toolTip())

    def _create_stage_reference_reader(self):
        reference_device = self.stage_reference.currentData()
        if reference_device == 'lsv':
            if not self.laser.connected:
                raise ValueError('Conecta el LSV seleccionado como referencia antes de iniciar.')
            return self.laser.query_velocity

        if not self.philips_counter.connected:
            raise ValueError('Conecta el contador Philips seleccionado como referencia antes de iniciar.')
        setup = self.philips_counter.last_setup
        if not setup:
            raise ValueError('Aplica primero una configuración de medición al contador Philips.')
        if setup.get('triggered'):
            raise ValueError(
                'La referencia por etapas necesita el PM 6669 en modo Libre · Free-Run.'
            )
        function = str(setup.get('function', '')).upper()
        if function in ('FREQ A', 'RPM A'):
            # LsvWorker owns and journals the Philips reads for stage gating.
            return None
        raise ValueError(
            'Para usar el Philips como referencia, configura FREQ A o RPM A. '
            'Las demás funciones no representan velocidad del rodillo.'
        )

    def _setup_settings_autosave(self):
        self.settings_save_timer = QtCore.QTimer(self)
        self.settings_save_timer.setSingleShot(True)
        self.settings_save_timer.setInterval(350)
        self.settings_save_timer.timeout.connect(self._save_settings)
        signals = (
            self.connection.currentTextChanged, self.reader_port.currentTextChanged,
            self.trigger_port.currentTextChanged, self.host.textChanged,
            self.tcpport.valueChanged, self.divisor.valueChanged,
            self.mode_combo.currentIndexChanged, self.duration.valueChanged,
            self.duration_unit.currentIndexChanged,
            self.cycles.valueChanged, self.pause.valueChanged,
            self.stage_mode.toggled,
            self.quantity_target.valueChanged, self.sampleperiod.valueChanged,
            self.offset.valueChanged, self.reference_counter.valueChanged,
            self.comparison_view.counter_display_unit.currentIndexChanged,
            self.comparison_view.linear_source.currentIndexChanged,
            self.comparison_view.roller_diameter_mm.textChanged,
            self.comparison_view.encoder_marks.textChanged,
            self.comparison_view.size_selector.currentTextChanged,
            self.pulse12.valueChanged, self.pulse10.valueChanged,
            self.trigger_pulse_mode.currentIndexChanged,
            self.trigger_delay_us.valueChanged,
            self.trigger_auto_on_start.toggled,
            self.manual_trigger_starts_measurement.toggled,
            self.trigger_buzzer_on_complete.toggled,
            self.trigger_buzzer_duration.valueChanged,
            self.manual_buzzer_duration.valueChanged,
            self.laser_unit.currentIndexChanged, self.laser_zero_zone.toggled,
            self.laser_zero_limit.valueChanged, self.laser_average.valueChanged,
            self.laser_hold.toggled, self.laser_hold_time.valueChanged,
            self.laser_track_delay.valueChanged,
            self.laser_length_trigger.currentIndexChanged,
            self.laser_sampling_mode.currentIndexChanged,
            self.laser_sample_frequency.valueChanged,
            self.reader_baudrate.currentIndexChanged,
            self.laser_length_offset.valueChanged,
            self.laser_length_interpolation.currentIndexChanged,
            self.laser_last_complete.toggled,
            self.laser_sync_outputs.toggled,
            self.laser_ext_arm.currentIndexChanged,
            self.laser_ext_logic.currentIndexChanged,
            self.laser_ext_mode.currentIndexChanged,
            self.laser_ext_pol1.currentIndexChanged,
            self.laser_ext_pol2.currentIndexChanged,
        )
        for signal in signals:
            signal.connect(self._schedule_settings_save)

    def _schedule_settings_save(self, *_args):
        timer = getattr(self, 'settings_save_timer', None)
        if timer is not None:
            timer.start()

    def _open_lsv_connection(self):
        if self.connection.currentText() == 'RS232':
            self.laser.open_serial(self.reader_port.currentText(), int(self.reader_baudrate.currentData()))
        else:
            self.laser.open_tcp(self.host.text().strip(), self.tcpport.value())
        # Solo consulta parámetros; no altera la configuración guardada en el sensor.
        if not self._read_lsv_settings(silent=True):
            self.laser.close()
            raise RuntimeError(
                'El puerto abrió, pero el LSV no confirmó comunicación al leer sus ajustes. '
                'Verifica la interfaz, el puerto, los baudios y que el software del fabricante '
                'no esté usando el mismo enlace.'
            )

    @staticmethod
    def _parse_lsv_parameters(response):
        payload = str(response).strip()
        if ':' in payload:
            payload = payload.split(':', 1)[1]
        params = {}
        for item in payload.split(','):
            if '=' not in item:
                continue
            name, value = item.split('=', 1)
            params[name.strip().upper()] = value.strip()
        return params

    def _update_laser_unit_labels(self, *_args):
        unit = 'ft/min' if self.laser_unit.currentData() == 1 else 'm/min'
        self.laser_zero_limit_label.setText(f'Límite de zona cero ({unit})')
        self.laser_zero_limit.setSuffix(f' {unit}')

    def _update_laser_length_hint(self, *_args):
        source = self.laser_length_trigger.currentData()
        hints = {
            0: 'El LSV entrega velocidad, pero no inicia longitud; CURRLEN puede quedarse en 0. Selecciona Remoto para controlar longitud desde la app.',
            1: 'La longitud depende de la señal en las entradas externas del LSV. Si esa señal baja al terminar un pulso TTL, la distancia se congela aunque siga la medición de velocidad. Selecciona Remoto para que Iniciar/Fin controle la longitud.',
            2: 'La longitud depende de Material Detect, función opcional del LSV.',
            3: 'La longitud depende de la configuración Cut Mode del LSV.',
            4: 'La app enviará REMTRIG:Start al iniciar y REMTRIG:Stop al terminar el tiempo o cantidad configurados.',
        }
        self.laser_length_hint.setText(hints.get(source, ''))

    def _mark_lsv_settings_dirty(self, *_args):
        if hasattr(self, 'laser_settings_status'):
            self.laser_settings_status.setText(
                'Cambios guardados localmente; pulsa “Aplicar al LSV” para enviarlos al sensor.'
            )

    def _read_lsv_settings(self, silent=False):
        if any(worker is not None and worker.isRunning() for worker in (
            self.worker, self.comparison_worker, self.calibration_worker,
        )):
            message = 'Espera a que termine el flujo del LSV antes de leer ajustes; así no se mezclan respuestas con muestras.'
            self.laser_settings_status.setText(message)
            if not silent:
                self._note(message)
            return False
        if not self.laser.connected:
            message = 'Conecta el LSV antes de leer sus ajustes.'
            self.laser_settings_status.setText(message)
            if not silent:
                self._note('ERROR: ' + message)
            return False
        try:
            unit = self._parse_lsv_parameters(self.laser.query_laser('UNIT?BASE'))
            acq = self._parse_lsv_parameters(
                self.laser.query_laser('ACQ?ENZERO,VMIN,AVG,HOLDV')
            )
            length = self._parse_lsv_parameters(
                self.laser.query_laser('LEN?TRIGSRC,OFFS,INT,LAST,SYNC,TRACK,HOLD')
            )
            external = self._parse_lsv_parameters(
                self.laser.query_laser('EXTTRIG?ARM,LOGIC,MODE,POL1,POL2')
            )
            base = int(unit['BASE'], 0)
            if base not in (0, 1):
                raise ValueError(f'Unidad base desconocida: {base}')
            self.laser.velocity_base_unit = base
            self.laser_unit.setCurrentIndex(self.laser_unit.findData(base))
            self.laser_zero_zone.setChecked(bool(int(acq['ENZERO'], 0)))
            self.laser_zero_limit.setValue(float(acq['VMIN']))
            self.laser_average.setValue(int(acq['AVG'], 0))
            self.laser_hold.setChecked(bool(int(acq['HOLDV'], 0)))
            self.laser_hold_time.setValue(int(length['HOLD'], 0))
            self.laser_track_delay.setValue(int(length['TRACK'], 0))
            offset = float(length['OFFS'])
            self.laser_length_offset.setValue(offset * 0.3048 if base == 1 else offset)
            self.laser_length_interpolation.setCurrentIndex(
                self.laser_length_interpolation.findData(int(length['INT'], 0)))
            self.laser_last_complete.setChecked(bool(int(length['LAST'], 0)))
            self.laser_sync_outputs.setChecked(bool(int(length['SYNC'], 0)))
            trigger_index = self.laser_length_trigger.findData(int(length['TRIGSRC'], 0))
            if trigger_index < 0:
                raise ValueError(f"Fuente de disparo de longitud desconocida: {length['TRIGSRC']}")
            self.laser_length_trigger.setCurrentIndex(trigger_index)
            for widget, key in (
                (self.laser_ext_arm, 'ARM'), (self.laser_ext_logic, 'LOGIC'),
                (self.laser_ext_mode, 'MODE'), (self.laser_ext_pol1, 'POL1'),
                (self.laser_ext_pol2, 'POL2'),
            ):
                index = widget.findData(int(external[key], 0))
                if index < 0:
                    raise ValueError(f'Valor LSV no admitido para {key}: {external[key]}')
                widget.setCurrentIndex(index)
            self._update_laser_length_hint()
            self._update_laser_unit_labels()
            self._save_settings()
            self.laser_settings_status.setText('Ajustes actuales leídos del sensor.')
            if not silent:
                self._note('Ajustes del LSV leídos correctamente.')
            return True
        except Exception as exc:
            self.laser_settings_status.setText(f'No se pudieron leer los ajustes: {exc}')
            if not silent:
                self._note(f'ERROR: no se pudieron leer los ajustes del LSV: {exc}')
            return False

    def _apply_lsv_settings(self):
        if not self.laser.connected:
            self._note('ERROR: conecta el LSV antes de aplicar sus ajustes.')
            return
        if self.worker and self.worker.isRunning():
            self._note('ERROR: detén la medición antes de cambiar ajustes del LSV.')
            return
        if any(worker is not None and worker.isRunning() for worker in (
            self.comparison_worker, self.calibration_worker,
        )):
            self._note('ERROR: detén primero el flujo activo del LSV antes de cambiar sus ajustes.')
            return
        try:
            base = int(self.laser_unit.currentData())
            enzero = int(self.laser_zero_zone.isChecked())
            vmin = format(self.laser_zero_limit.value(), '.6f')
            average = self.laser_average.value()
            hold_velocity = int(self.laser_hold.isChecked())
            hold_time_safe = self.laser_hold_time.value() >= 100
            device_offset = (self.laser_length_offset.value() / 0.3048
                             if base == 1 else self.laser_length_offset.value())
            serialized_offset = float(format(device_offset, '.6f'))
            expected = {
                'BASE': base, 'ENZERO': enzero, 'VMIN': float(vmin),
                'AVG': average, 'HOLDV': hold_velocity,
                'TRIGSRC': int(self.laser_length_trigger.currentData()),
                'OFFS': serialized_offset * 0.3048 if base == 1 else serialized_offset,
                'INT': int(self.laser_length_interpolation.currentData()),
                'LAST': int(self.laser_last_complete.isChecked()),
                'SYNC': int(self.laser_sync_outputs.isChecked()),
                'TRACK': self.laser_track_delay.value(),
                'ARM': int(self.laser_ext_arm.currentData()),
                'LOGIC': int(self.laser_ext_logic.currentData()),
                'MODE': int(self.laser_ext_mode.currentData()),
                'POL1': int(self.laser_ext_pol1.currentData()),
                'POL2': int(self.laser_ext_pol2.currentData()),
            }
            if hold_time_safe:
                expected['HOLD'] = self.laser_hold_time.value()

            self.laser.query_laser(f'UNIT:BASE={base}')
            self.laser.query_laser(
                f'ACQ:ENZERO={enzero},VMIN={vmin},AVG={average},HOLDV={hold_velocity}'
            )
            length_parameters = [
                f'TRIGSRC={self.laser_length_trigger.currentData()}',
                f'OFFS={self.laser_length_offset.value() / 0.3048 if base == 1 else self.laser_length_offset.value():.6f}',
                f'INT={self.laser_length_interpolation.currentData()}',
                f'LAST={int(self.laser_last_complete.isChecked())}',
                f'SYNC={int(self.laser_sync_outputs.isChecked())}',
                f'TRACK={self.laser_track_delay.value()}',
            ]
            if hold_time_safe:
                length_parameters.append(f'HOLD={self.laser_hold_time.value()}')
            self.laser.query_laser('LEN:' + ','.join(length_parameters))
            self.laser.query_laser(
                f'EXTTRIG:ARM={self.laser_ext_arm.currentData()},'
                f'LOGIC={self.laser_ext_logic.currentData()},'
                f'MODE={self.laser_ext_mode.currentData()},'
                f'POL1={self.laser_ext_pol1.currentData()},POL2={self.laser_ext_pol2.currentData()}'
            )
            if not self._read_lsv_settings(silent=True):
                raise RuntimeError(self.laser_settings_status.text())
            actual = {
                'BASE': int(self.laser_unit.currentData()),
                'ENZERO': int(self.laser_zero_zone.isChecked()),
                'VMIN': self.laser_zero_limit.value(),
                'AVG': self.laser_average.value(),
                'HOLDV': int(self.laser_hold.isChecked()),
                'TRIGSRC': int(self.laser_length_trigger.currentData()),
                'OFFS': self.laser_length_offset.value(),
                'INT': int(self.laser_length_interpolation.currentData()),
                'LAST': int(self.laser_last_complete.isChecked()),
                'SYNC': int(self.laser_sync_outputs.isChecked()),
                'TRACK': self.laser_track_delay.value(),
                'ARM': int(self.laser_ext_arm.currentData()),
                'LOGIC': int(self.laser_ext_logic.currentData()),
                'MODE': int(self.laser_ext_mode.currentData()),
                'POL1': int(self.laser_ext_pol1.currentData()),
                'POL2': int(self.laser_ext_pol2.currentData()),
            }
            if hold_time_safe:
                actual['HOLD'] = self.laser_hold_time.value()
            mismatches = settings_mismatches(expected, actual)
            if mismatches:
                raise RuntimeError('El LSV no confirmó los valores solicitados: ' + ', '.join(mismatches))
            if hold_time_safe:
                self._note('Configuración de velocidad y longitud aplicada y verificada en el LSV.')
            else:
                self.laser_settings_status.setText(
                    'Ajustes aplicados. HOLD se dejó sin cambios porque el valor actual es menor de 100 ms; el manual recomienda no usar menos sin consultar Polytec.'
                )
                self._note('Ajustes aplicados; HOLD menor de 100 ms se dejó sin cambios por recomendación del manual.')
        except Exception as exc:
            self.laser_settings_status.setText(f'No se pudieron aplicar los ajustes: {exc}')
            self._note(f'ERROR: no se pudieron aplicar ajustes al LSV: {exc}')

    def _save_lsv_flash(self):
        if not self.laser.connected:
            self._note('ERROR: conecta el LSV antes de guardar sus ajustes.')
            return
        if self.worker and self.worker.isRunning():
            self._note('ERROR: detén la adquisición antes de guardar ajustes permanentes.')
            return
        if any(worker is not None and worker.isRunning() for worker in (
            self.comparison_worker, self.calibration_worker,
        )):
            self._note('ERROR: detén primero el flujo activo del LSV antes de guardar ajustes.')
            return
        try:
            self.laser.query_laser('STORE')
            message = 'Ajustes enviados a la memoria del LSV. No desconectes ni apagues el sensor durante al menos 7 segundos.'
            self.laser_settings_status.setText(message)
            self._note(message)
        except Exception as exc:
            self.laser_settings_status.setText(f'No se pudieron guardar los ajustes en memoria: {exc}')
            self._note(f'ERROR: no se pudieron guardar ajustes del LSV: {exc}')

    def _auto_connect_lsv(self):
        if self.laser.connected:
            return
        try:
            self._open_lsv_connection()
            self._update_connection_mode()
            self._start_lsv_preview()
            self._note('LSV conectado automáticamente con la configuración guardada.')
        except Exception as exc:
            self._set_connection_badge(self.lsv_indicator, 'LSV', False)
            self._set_connection_badge(self.trigger_indicator, 'Trigger', self.trigger.connected)
            self.start_btn.setEnabled(False)
            self._note(f'No se pudo conectar automáticamente al LSV: {exc}')
            self._show_ribbon_page(0)

    def _update_counter_badge(self):
        connected = self.philips_counter.connected
        detail = 'PM 6669' if connected else 'Desconectado'
        self._set_connection_badge(
            self.counter_indicator, 'Contador', connected, detail,
            optional=not connected,
        )
        if connected:
            resource = self.philips_counter.resource_name or 'GPIB'
            identity = self.philips_counter.identity or 'PM 6669'
            self.counter_indicator.setToolTip(
                f'{identity} conectado en {resource}. Clic para desconectar.'
            )
        self.detect_philips_counter_btn.setText(
            'Desconectar contador' if connected else 'Conectar contador Philips'
        )

    def _toggle_philips_counter(self):
        worker_running = any(worker is not None and worker.isRunning() for worker in (
            self.worker, self.comparison_worker,
        ))
        if worker_running:
            self._note('Detén la medición o comparación antes de desconectar el contador.')
            return
        if self.philips_counter.connected:
            self.philips_counter.close()
            self._reset_comparison_average()
            self._update_counter_badge()
            self._update_comparison_controls()
            self._note('Contador Philips desconectado.')
            return
        self._detect_philips_counter()
        if not self.philips_counter.connected:
            self._show_ribbon_page(4)

    def _detect_philips_counter(self):
        self.philips_counter_status.setText('Buscando contadores PM 6669 en los recursos GPIB…')
        self.detect_philips_counter_btn.setEnabled(False)
        self.apply_counter_settings_btn.setEnabled(False)
        self.measure_counter_btn.setEnabled(False)
        try:
            found = self.philips_counter.discover()
            if found:
                resource, identity = found[0]
                options = describe_identity_options(identity)
                message = f'Contador detectado: {identity} · {resource}\nOpciones: {options}'
                self.philips_counter_status.setText(message)
                self._note(message)
                self.apply_counter_settings_btn.setEnabled(True)
                self.counter_result.setText('Sin lectura')
            else:
                if not any(str(r).upper().startswith('GPIB') for r in self.philips_counter.resources_seen):
                    message = (
                        'VISA no muestra recursos GPIB. Verifica el adaptador GPIB y su controlador VISA; '
                        'el PM 6669 requiere la opción GPIB PM 9604.'
                    )
                else:
                    message = (
                        'No se encontró un PM 6669 en los recursos GPIB visibles. Verifica que esté encendido, '
                        'que la dirección GPIB del equipo aparezca en VISA y que tenga instalada la opción PM 9604.'
                    )
                self.philips_counter_status.setText(message)
                self._note('Contador Philips no detectado por GPIB.')
        except Exception as exc:
            message = f'No se pudo consultar GPIB/VISA: {exc}'
            self.philips_counter_status.setText(message)
            self._note(message)
        finally:
            self._reset_comparison_average()
            self.detect_philips_counter_btn.setEnabled(True)
            self._update_counter_badge()
            self._update_comparison_controls()

    def _apply_counter_settings(self):
        try:
            command = self.philips_counter.apply_measurement_settings(
                function=self.counter_function.currentData(),
                measuring_time_s=self.counter_measuring_time.value(),
                triggered=bool(self.counter_trigger_mode.currentData()),
                timeout_s=(self.counter_timeout.value()
                           if self.counter_trigger_mode.currentData() else 0),
                output_mode=self.counter_output_mode.currentData(),
            )
            self.philips_counter_status.setText(
                self.philips_counter_status.text() + f'\nConfiguración aplicada: {command}'
            )
            self.counter_result.setText('Configuración aplicada; listo para tomar una lectura.')
            self.measure_counter_btn.setEnabled(True)
            self._reset_comparison_average()
            self._update_comparison_controls()
        except Exception as exc:
            self.counter_result.setText(f'No se pudo configurar: {exc}')
            self._note(f'Error al configurar PM 6669: {exc}')

    def _measure_counter_once(self):
        if not self.philips_counter.last_setup:
            self.counter_result.setText('Aplica las opciones antes de tomar una lectura.')
            return
        try:
            result = self.philips_counter.measure_once(
                function=self.philips_counter.last_setup['function']
            )
            self.counter_result.setText(
                f"{result['value']:.9g} {result['unit']} · {result['function']}"
            )
            self._note(f"PM 6669: {result['value']:.9g} {result['unit']}")
        except Exception as exc:
            self.counter_result.setText(f'Error de lectura: {exc}')
            self._note(f'Error de lectura PM 6669: {exc}')

    def _update_comparison_controls(self):
        worker_running = (self.comparison_worker is not None
                          and self.comparison_worker.isRunning())
        setup = self.philips_counter.last_setup
        acquisition_running = (self.worker is not None and self.worker.isRunning())
        self._set_stage_controls_enabled(self.stage_mode.isChecked())
        calibration_running = (
            self.calibration_worker is not None and self.calibration_worker.isRunning()
        )
        timing_calibration_running = (
            self.trigger_timing_calibration_worker is not None
            and self.trigger_timing_calibration_worker.isRunning()
        )
        busy = acquisition_running or calibration_running or timing_calibration_running
        self.compare_averages_btn.setEnabled(not busy)
        if hasattr(self, 'comparison_view'):
            self.comparison_view.set_running(worker_running)
        self.counter_function.setEnabled(not worker_running and not timing_calibration_running)
        self.counter_measuring_time.setEnabled(not worker_running and not timing_calibration_running)
        self.counter_trigger_mode.setEnabled(not worker_running and not timing_calibration_running)
        self.counter_timeout.setEnabled(
            not worker_running and not timing_calibration_running
            and bool(self.counter_trigger_mode.currentData())
        )
        self.counter_output_mode.setEnabled(not worker_running and not timing_calibration_running)
        self.apply_counter_settings_btn.setEnabled(
            not worker_running and not timing_calibration_running
            and self.philips_counter.connected
        )
        self.measure_counter_btn.setEnabled(
            not worker_running and not timing_calibration_running
            and self.philips_counter.connected and bool(setup)
        )
        self.detect_philips_counter_btn.setEnabled(
            not worker_running and not timing_calibration_running
        )

    def _measurement_worker_exited(self):
        """Refresh controls after QThread.finished, not just its completed data signal."""
        if self.worker is not None and self.worker.isRunning():
            return
        self._update_connection_mode()
        self._update_comparison_controls()
        self._start_lsv_preview()

    def _open_comparison_view(self):
        self.comparison_view.show()
        self.comparison_view.raise_()
        self.comparison_view.activateWindow()

    def _start_comparison(self):
        if (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning()):
            self.comparison_progress.setText(
                'Espera a que termine la calibración experimental del trigger.'
            )
            return
        if self.worker is not None and self.worker.isRunning():
            self.comparison_progress.setText('Finaliza la adquisición LSV antes de comparar.')
            return
        if self.calibration_worker is not None and self.calibration_worker.isRunning():
            self.comparison_progress.setText('Espera a que termine la calibración del LSV.')
            return
        if not self.laser.connected:
            self.comparison_progress.setText('El LSV no ha confirmado comunicación.')
            return
        if not self.philips_counter.connected:
            self.comparison_progress.setText('Detecta el PM 6669 antes de comparar.')
            return
        display_unit = self.comparison_view.counter_display_unit.currentData()
        if display_unit == 'Hz':
            function = 'FREQ A'
        elif display_unit == 'rpm':
            function = 'RPM A'
        else:
            function = self.comparison_view.linear_source.currentData()
        diameter_m = None
        marks_per_revolution = None
        if display_unit == 'm/min':
            try:
                diameter_mm = float(self.comparison_view.roller_diameter_mm.text().strip())
                if not math.isfinite(diameter_mm) or diameter_mm <= 0:
                    raise ValueError
                diameter_m = diameter_mm / 1000
                if function == 'FREQ A':
                    marks_per_revolution = int(self.comparison_view.encoder_marks.text().strip())
                    if marks_per_revolution <= 0:
                        raise ValueError
            except (ValueError, OverflowError):
                self.comparison_progress.setText(
                    'Para m/min indica un diámetro válido del rodillo; con Hz también indica los pulsos por vuelta.'
                )
                self.comparison_view.progress.setText(self.comparison_progress.text())
                return
        function_index = self.counter_function.findData(function)
        if function_index < 0:
            self.comparison_progress.setText(f'El contador no ofrece la función {function}.')
            self.comparison_view.progress.setText(self.comparison_progress.text())
            return
        self.counter_function.setCurrentIndex(function_index)
        setup = self.philips_counter.last_setup
        if setup is None or setup.get('function') != function:
            self._apply_counter_settings()
            setup = self.philips_counter.last_setup
        if not setup or setup.get('function') != function:
            self.comparison_progress.setText(
                'No se pudieron aplicar automáticamente las opciones actuales del PM 6669.'
            )
            self.comparison_view.progress.setText(self.comparison_progress.text())
            return
        self.comparison_display_unit = display_unit
        self.comparison_diameter_m = diameter_m
        self.comparison_marks_per_revolution = marks_per_revolution
        self.comparison_lsv_batch_count = 0
        self.comparison_latest_lsv_average = None
        self.comparison_counter_average = None
        self.comparison_counter_unit = None
        self.comparison_counter_count = 0
        self._render_comparison_average()
        self.comparison_worker = ComparisonWorker(
            self.laser,
            self.philips_counter,
            function=function,
            stream_frequency_hz=self.laser_sample_frequency.value(),
            parent=self,
        )
        self.comparison_worker.progress.connect(self._comparison_progress)
        self.comparison_worker.lsv_batch_updated.connect(self._comparison_lsv_batch_updated)
        self.comparison_worker.counter_average_updated.connect(self._comparison_counter_updated)
        self.comparison_worker.completed.connect(self._comparison_completed)
        self.comparison_worker.error.connect(self._comparison_error)
        self.comparison_worker.finished.connect(self._comparison_finished)
        self.comparison_progress.setText(
            'Comparación activa: promedio LSV cada 100 mediciones; acumulando lecturas del contador…'
        )
        self.comparison_view.progress.setText(self.comparison_progress.text())
        self.compare_averages_btn.setEnabled(False)
        self._stop_lsv_preview()
        self.comparison_worker.start()
        self._update_connection_mode()

    def _comparison_progress(self, message):
        self.comparison_progress.setText(str(message))
        if hasattr(self, 'comparison_view'):
            self.comparison_view.progress.setText(str(message))

    def _comparison_lsv_batch_updated(self, batch):
        self.comparison_lsv_batch_count += 1
        self.comparison_latest_lsv_average = float(batch['average_m_min'])
        self.comparison_progress.setText(
            f"Promedio LSV #{batch['batch_number']} listo con {batch['sample_count']} mediciones."
        )
        self._render_comparison_average()

    def _comparison_counter_updated(self, reading):
        average = float(reading['average'])
        unit = str(reading['unit'])
        if getattr(self, 'comparison_display_unit', None) == 'm/min':
            if unit == 'Hz':
                average = hz_a_velocidad_m_min(
                    average, self.comparison_diameter_m,
                    self.comparison_marks_per_revolution,
                )
            elif unit == 'rpm':
                average = rpm_a_velocidad_m_min(average, self.comparison_diameter_m)
            unit = 'm/min'
        self.comparison_counter_average = average
        self.comparison_counter_count = int(reading['count'])
        self.comparison_counter_unit = unit
        self._render_comparison_average()

    def _comparison_completed(self):
        if self.comparison_worker is not None and self.comparison_worker.was_cancelled():
            self.comparison_progress.setText('Comparación detenida; se conservaron los promedios obtenidos.')
        self._update_connection_mode()

    def _comparison_error(self, message):
        self.comparison_progress.setText(f'Aviso de lectura: {message}')
        if hasattr(self, 'comparison_view'):
            self.comparison_view.progress.setText(f'Aviso de lectura: {message}')
        if hasattr(self, 'comparison_view'):
            self.comparison_view.status.setText(str(message))
            self.comparison_view.status.setProperty('comparisonState', 'warning')
            self.comparison_view.status.style().unpolish(self.comparison_view.status)
            self.comparison_view.status.style().polish(self.comparison_view.status)
        self._note(f'Error en comparación LSV / PM 6669: {message}')

    def _comparison_finished(self):
        self._update_connection_mode()
        self._start_lsv_preview()

    def _render_comparison_average(self):
        lsv_text = ('Esperando el primer bloque de 100 mediciones del LSV.'
                    if self.comparison_latest_lsv_average is None else
                    f"Promedio del bloque {self.comparison_lsv_batch_count} · 100 mediciones")
        pm_text = ('Esperando lecturas del contador Philips.'
                   if self.comparison_counter_average is None else
                   f"Promedio acumulado · {self.comparison_counter_count} lecturas")
        lsv_value = ('— m/min' if self.comparison_latest_lsv_average is None else
                     f'{self.comparison_latest_lsv_average:.4f} m/min')
        pm_value = ('—' if self.comparison_counter_average is None else
                    f'{self.comparison_counter_average:.6g} {self.comparison_counter_unit}')
        display_unit = getattr(self, 'comparison_display_unit', None)
        status = ('Promedios en m/min usando el diámetro del rodillo y la lectura del contador.'
                  if display_unit == 'm/min' else
                  'Para comparar con colores elige m/min y define la geometría del rodillo. '
                  'Hz y rpm se muestran en su unidad original.')
        self.comparison_summary.setText(status)
        state = 'neutral'
        if (self.comparison_latest_lsv_average is not None
                and self.comparison_counter_average is not None
                and self.comparison_counter_unit == 'm/min'):
            try:
                result = compare_averages(
                    [self.comparison_latest_lsv_average],
                    self.comparison_counter_average,
                    tolerance_percent=1.0,
                )
                difference_percent = result['difference_percent']
                state = result['classification']
                labels = {'close': 'Mediciones cercanas', 'higher': 'LSV más alto',
                          'lower': 'LSV más bajo'}
                status = f'{labels[state]} · diferencia {difference_percent:+.2f}%.'
            except ValueError as exc:
                status = f'No se pudo comparar el promedio: {exc}'
                state = 'warning'
        self.comparison_summary.setText(status)
        self.comparison_summary.setProperty('comparisonState', state)
        if hasattr(self, 'comparison_view'):
            self.comparison_view.set_readings(lsv_value, pm_value, status, state)
        self._refresh_comparison_style()

    def _refresh_comparison_style(self):
        self.comparison_summary.style().unpolish(self.comparison_summary)
        self.comparison_summary.style().polish(self.comparison_summary)

    def _cancel_comparison(self):
        if self.comparison_worker is not None and self.comparison_worker.isRunning():
            self.comparison_worker.request_stop()
            self.comparison_progress.setText('Detención solicitada; esperando lectura actual del contador…')

    def _reset_comparison_average(self):
        if self.comparison_worker is not None and self.comparison_worker.isRunning():
            self.comparison_worker.reset_averages()
            self.comparison_progress.setText(
                'Promedios reiniciados; la comparación automática sigue activa.'
            )
        else:
            self.comparison_progress.setText('Promedios reiniciados.')
        self.comparison_lsv_batch_count = 0
        self.comparison_latest_lsv_average = None
        self.comparison_counter_average = None
        self.comparison_counter_unit = None
        self.comparison_counter_count = 0
        self._render_comparison_average()

    def _apply_theme(self, dark):
        palette = ({
            'window': '#171c23', 'surface': '#202731', 'raised': '#28323e',
            'input': '#171d25', 'text': '#e6edf5', 'muted': '#b2bdca',
            'border': '#3b4857', 'accent': '#2474b3', 'accent_hover': '#236da5', 'accent_text': '#9bd1ff',
            'alternate': '#252f3a', 'grid': '#3a4654', 'warning_bg': '#3b3020',
            'warning_text': '#f1d49a', 'warning_border': '#80683a',
            'status_bg': '#263b50', 'status_text': '#c9e3fb', 'error_bg': '#482a2c',
            'error_text': '#ffd5d5', 'status_warning_bg': '#3b3121', 'status_warning_text': '#f1d49a',
            'connected_bg': '#203d2f', 'connected_text': '#b7f7d0',
            'disconnected_bg': '#3b3121', 'disconnected_text': '#f1d49a',
        } if dark else {
            'window': '#f3f6fa', 'surface': '#ffffff', 'raised': '#f1f5f9',
            'input': '#ffffff', 'text': '#172033', 'muted': '#52657a',
            'border': '#dce3ed', 'accent': '#1769aa', 'accent_hover': '#10578f', 'accent_text': '#1769aa',
            'alternate': '#f7f9fc', 'grid': '#e8edf3', 'warning_bg': '#fff3d6',
            'warning_text': '#713b08', 'warning_border': '#f1d28c',
            'status_bg': '#e9f4ff', 'status_text': '#15528a', 'error_bg': '#fff0f0',
            'error_text': '#922b2b', 'status_warning_bg': '#fef3c7', 'status_warning_text': '#713f12',
            'connected_bg': '#e7f6ec', 'connected_text': '#14532d',
            'disconnected_bg': '#fef3c7', 'disconnected_text': '#713f12',
        })
        qt_palette = QtGui.QPalette()
        palette_roles = {
            QtGui.QPalette.ColorRole.Window: palette['window'],
            QtGui.QPalette.ColorRole.WindowText: palette['text'],
            QtGui.QPalette.ColorRole.Base: palette['input'],
            QtGui.QPalette.ColorRole.AlternateBase: palette['alternate'],
            QtGui.QPalette.ColorRole.ToolTipBase: palette['surface'],
            QtGui.QPalette.ColorRole.ToolTipText: palette['text'],
            QtGui.QPalette.ColorRole.Text: palette['text'],
            QtGui.QPalette.ColorRole.Button: palette['raised'],
            QtGui.QPalette.ColorRole.ButtonText: palette['text'],
            QtGui.QPalette.ColorRole.Highlight: palette['accent'],
            QtGui.QPalette.ColorRole.HighlightedText: '#ffffff',
            QtGui.QPalette.ColorRole.PlaceholderText: palette['muted'],
        }
        for role, color in palette_roles.items():
            qt_palette.setColor(role, QtGui.QColor(color))
        QtWidgets.QApplication.instance().setPalette(qt_palette)
        self.chart.dark_mode = bool(dark)
        self.chart.update()
        if self.full_chart_dialog is not None:
            self.full_chart_dialog.set_data(self.rows, bool(dark))
        QtWidgets.QApplication.instance().setStyleSheet(f'''
            QMainWindow {{ background:{palette['window']}; }}
            QWidget {{ color:{palette['text']}; font-size:10pt; }}
            QMenu {{ color:{palette['text']}; background:{palette['surface']}; border:1px solid {palette['border']}; padding:4px; }}
            QMenu::item {{ padding:6px 22px 6px 10px; }}
            QMenu::item:selected {{ color:#ffffff; background:{palette['accent_hover']}; }}
            QMenu::item:disabled {{ color:{palette['muted']}; }}
            QWidget#mainSurface {{ background:{palette['window']}; }}
            QDialog, QMessageBox, QFileDialog {{ color:{palette['text']}; background:{palette['surface']}; }}
            QDialog QLabel, QMessageBox QLabel, QFileDialog QLabel {{ color:{palette['text']}; background:transparent; }}
            QDialogButtonBox QPushButton, QMessageBox QPushButton {{ min-width:88px; min-height:30px; }}
            QLabel#subtitle, QLabel#metricCaption {{ color:{palette['muted']}; }}
            QPushButton#connectionBadge {{ padding:6px 10px; border-radius:4px; font-weight:600; min-height:32px; }}
            QPushButton#connectionBadge[connected="true"] {{ color:{palette['connected_text']}; background:{palette['connected_bg']}; border:1px solid {palette['border']}; }}
            QPushButton#connectionBadge[connected="false"] {{ color:{palette['disconnected_text']}; background:{palette['disconnected_bg']}; border:1px solid {palette['border']}; }}
            QPushButton#connectionBadge[optional="true"] {{ color:{palette['muted']}; background:{palette['raised']}; border:1px solid {palette['border']}; }}
            QPushButton#connectionBadge:focus {{ border:2px solid {palette['accent']}; }}
            QGroupBox {{ background:{palette['surface']}; border:1px solid {palette['border']}; border-radius:6px; margin-top:12px; padding:10px; font-weight:600; }}
            QGroupBox::title {{ subcontrol-origin:margin; left:10px; padding:0 4px; }}
            QFrame#metricCard, QPushButton#metricCard {{ background:{palette['surface']}; border:1px solid {palette['border']}; border-radius:5px; padding:0; }}
            QPushButton#metricCard {{ min-height:0; }}
            QPushButton#metricCard:hover, QPushButton#metricCard:focus {{ border-color:{palette['text']}; }}
            QPushButton#liveVelocityCard {{ min-height:72px; background:{palette['surface']}; border:2px solid {palette['accent']}; border-radius:5px; padding:0; }}
            QPushButton#liveVelocityCard:hover, QPushButton#liveVelocityCard:focus {{ border-color:{palette['accent_hover']}; }}
            QPushButton#liveVelocityCard QLabel#metricCaption {{ font-size:11px; }}
            QPushButton#liveVelocityCard QLabel#liveVelocityValue {{ font-size:26px; }}
            QLabel#metricValue {{ color:{palette['text']}; font-size:16px; font-weight:700; }}
            QLabel#metricCaption {{ font-size:10px; font-weight:600; }}
            QLabel#statusText {{ background:{palette['status_bg']}; color:{palette['status_text']}; border:1px solid {palette['border']}; border-radius:5px; padding:8px; font-weight:600; }}
            QLabel#statusText[tone="warning"] {{ background:{palette['status_warning_bg']}; color:{palette['status_warning_text']}; }}
            QLabel#statusText[tone="error"] {{ background:{palette['error_bg']}; color:{palette['error_text']}; }}
            QLabel#comparisonResult {{ padding:14px; border:1px solid {palette['border']}; border-radius:6px; font-size:16px; font-weight:700; }}
            QLabel#comparisonResult[comparisonState="higher"] {{ background:{palette['connected_bg']}; color:{palette['connected_text']}; }}
            QLabel#comparisonResult[comparisonState="close"] {{ background:{palette['status_warning_bg']}; color:{palette['status_warning_text']}; }}
            QLabel#comparisonResult[comparisonState="lower"] {{ background:{palette['error_bg']}; color:{palette['error_text']}; }}
            QLabel#comparisonResult[comparisonState="warning"] {{ background:{palette['warning_bg']}; color:{palette['warning_text']}; }}
            QLabel#comparisonResult[comparisonState="neutral"] {{ background:{palette['raised']}; color:{palette['text']}; }}
            QPushButton {{ color:{palette['text']}; background:{palette['raised']}; border:1px solid {palette['border']}; border-radius:5px; padding:8px 11px; min-height:32px; }}
            QPushButton:hover {{ background:{palette['border']}; }}
            QPushButton:focus {{ border:2px solid {palette['accent']}; }}
            QPushButton:disabled {{ color:{palette['muted']}; background:{palette['raised']}; }}
            QPushButton#primaryAction {{ color:white; background:{palette['accent']}; border-color:{palette['accent']}; font-weight:700; }}
            QPushButton#ribbonCategory {{ color:{palette['muted']}; background:{palette['raised']}; border:1px solid {palette['border']}; padding:7px 12px; }}
            QPushButton#ribbonCategory:checked {{ color:{palette['accent_text']}; background:{palette['surface']}; border-bottom:2px solid {palette['accent']}; font-weight:700; }}
            QPushButton#primaryAction:hover {{ background:{palette['accent_hover']}; }}
            QPushButton#stopAction {{ color:{palette['error_text']}; background:{palette['error_bg']}; }}
            QTabWidget::pane {{ border:1px solid {palette['border']}; background:{palette['surface']}; }}
            QTabBar::tab {{ color:{palette['muted']}; background:{palette['raised']}; border:1px solid {palette['border']}; padding:8px 14px; }}
            QTabBar::tab:selected {{ color:{palette['accent_text']}; background:{palette['surface']}; border-bottom:2px solid {palette['accent']}; font-weight:700; }}
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, WheelSafeComboBox, WheelSafeSpinBox, WheelSafeDoubleSpinBox {{ color:{palette['text']}; background:{palette['input']}; selection-background-color:{palette['accent']}; padding:6px; border:1px solid {palette['border']}; border-radius:4px; min-height:30px; }}
            QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, WheelSafeComboBox:focus, WheelSafeSpinBox:focus, WheelSafeDoubleSpinBox:focus {{ border:2px solid {palette['accent']}; }}
            QScrollArea {{ background:{palette['surface']}; border:0; }}
            QScrollBar:vertical {{ background:{palette['raised']}; width:12px; margin:0; }}
            QScrollBar:horizontal {{ background:{palette['raised']}; height:12px; margin:0; }}
            QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{ background:{palette['border']}; min-height:24px; min-width:24px; border-radius:5px; }}
            QScrollBar::add-line, QScrollBar::sub-line {{ width:0; height:0; }}
            QScrollBar::add-page, QScrollBar::sub-page {{ background:{palette['raised']}; }}
            QComboBox QAbstractItemView, WheelSafeComboBox QAbstractItemView {{ color:{palette['text']}; background:{palette['surface']}; selection-background-color:{palette['accent']}; }}
            QTableWidget, QPlainTextEdit {{ color:{palette['text']}; background:{palette['surface']}; alternate-background-color:{palette['alternate']}; gridline-color:{palette['grid']}; selection-background-color:{palette['accent']}; }}
            QTableWidget::item {{ padding:4px; }}
            QHeaderView::section {{ color:{palette['text']}; background:{palette['raised']}; padding:8px; min-height:30px; border:0; border-bottom:1px solid {palette['border']}; font-weight:600; }}
            QSplitter::handle {{ background:{palette['border']}; }}
        ''')
        self._apply_stage_progress_style()

    def _apply_stage_progress_style(self):
        if not hasattr(self, 'stage_progress_card'):
            return
        dark = self.dark_toggle.isChecked()
        colors = ({
            'outside': ('#482a2c', '#ffd5d5', '#ff8585'),
            'stabilizing': ('#3b3121', '#f1d49a', '#b99958'),
            'inside': ('#203d2f', '#b7f7d0', '#55a77b'),
            'waiting': ('#263b50', '#c9e3fb', '#6f9bc2'),
        } if dark else {
            'outside': ('#fff0f0', '#922b2b', '#e6a0a0'),
            'stabilizing': ('#fef3c7', '#713f12', '#f1d28c'),
            'inside': ('#e7f6ec', '#14532d', '#83c99a'),
            'waiting': ('#e9f4ff', '#15528a', '#9bbfe0'),
        })
        background, foreground, border = colors.get(
            str(self.stage_progress_card.property('stageState')), colors['waiting']
        )
        self.stage_progress_card.setStyleSheet(
            'QFrame#stageProgressCard {'
            f'background-color:{background}; color:{foreground}; '
            f'border:1px solid {border}; border-radius:5px;'
            '} QFrame#stageProgressCard QLabel {'
            f'color:{foreground}; background:transparent; border:0;'
            '}'
        )

    def _populate_ports(self):
        try:
            from serial.tools import list_ports
            ports = list(list_ports.comports())
            names=[p.device for p in ports]
            self._arduino_ports = {
                p.device for p in ports
                if getattr(p, 'vid', None) == 0x2341
                or 'arduino' in str(getattr(p, 'description', '')).lower()
            }
            self._arduino_port_hint = next(iter(sorted(self._arduino_ports)), None)
        except ImportError:
            names=[]
            self._arduino_ports=set()
            self._arduino_port_hint=None
        for combo in (self.reader_port,self.trigger_port):
            current=combo.currentText()
            combo.clear();combo.addItems(names);combo.setCurrentText(current)

    def _note(self, message):
        lower_message = message.lower()
        is_error = (message.startswith('ERROR:') or message.startswith('Error')
                    or 'no se pudo conectar' in lower_message)
        self.status_text.setText(message)
        self.status_text.setToolTip(message)
        if is_error:
            tone = 'error'
        elif (('desconectado' in lower_message
               and 'opcional desconectado' not in lower_message)
              or 'falta conectar' in lower_message
              or 'no está listo' in lower_message):
            tone = 'warning'
        else:
            tone = 'info'
        self.status_text.setProperty('tone', tone)
        self.status_text.style().unpolish(self.status_text)
        self.status_text.style().polish(self.status_text)
        self.log.appendPlainText(f'[{datetime.now():%H:%M:%S}] {message}')

    def _update_connection_mode(self):
        running = self.worker is not None and self.worker.isRunning()
        calibrating = (
            (self.calibration_worker is not None and self.calibration_worker.isRunning())
            or (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning())
        )
        comparing = self.comparison_worker is not None and self.comparison_worker.isRunning()
        lsv_connected = self.laser.connected
        trigger_connected = self.trigger.connected
        trigger_required = self.trigger_auto_on_start.isChecked()
        two_pulse_interval_missing = (
            self.trigger_pulse_mode.currentData() == 'two_pulses'
            and not 0 < self._effective_trigger_interval_microseconds() <= 600_000_000
        )
        effective_trigger_width = self._effective_trigger_pulse_microseconds(
            trigger_required
        )
        trigger_config_ready = (
            0 < effective_trigger_width <= 600_000_000
            and (self.trigger_pulse_mode.currentData() != 'two_pulses'
                 or 0 < self._effective_trigger_interval_microseconds() <= 600_000_000)
            and bool(self._selected_trigger_outputs())
        )
        self._set_connection_badge(self.lsv_indicator, 'LSV', lsv_connected)
        if self.trigger.mode == 'kistler_v2':
            trigger_detail = 'Kistler V2 · solo lectura'
        elif self.trigger.mode == 'v1' and self.trigger_auto_on_start.isChecked():
            trigger_detail = 'TTL V1 · automático'
        elif self.trigger.mode == 'v1' and self.manual_trigger_starts_measurement.isChecked():
            trigger_detail = 'TTL V1 · manual'
        elif self.trigger.mode == 'v1':
            trigger_detail = 'TTL V1 · listo, sin usar'
        else:
            trigger_detail = None
        if not trigger_connected:
            trigger_detail = 'Requerido · desconectado' if trigger_required else 'Opcional'
        self._set_connection_badge(
            self.trigger_indicator, 'Trigger', trigger_connected, trigger_detail,
            optional=not trigger_connected and not trigger_required,
        )
        if trigger_connected:
            if self.trigger_auto_on_start.isChecked():
                trigger_usage = 'Se enviará TTL automáticamente al iniciar una medición.'
            elif self.manual_trigger_starts_measurement.isChecked():
                trigger_usage = 'Se enviará TTL al pulsar «Enviar TTL y medir».'
            else:
                trigger_usage = 'Conectado y listo; no enviará TTL al pulsar Iniciar.'
            self.trigger_indicator.setToolTip(trigger_usage)
        self._update_counter_badge()
        connection_busy = running or calibrating or comparing
        self._update_measurement_mode()
        self.lsv_indicator.setEnabled(not connection_busy)
        self.trigger_indicator.setEnabled(not connection_busy)
        self.counter_indicator.setEnabled(not running and not comparing and not calibrating)
        v2_read_only = trigger_connected and self.trigger.mode == 'kistler_v2'
        self.pulse12.setEnabled(not v2_read_only)
        self.pulse10.setEnabled(not v2_read_only)
        trigger_status = getattr(self.trigger, 'last_status', None)
        if trigger_connected and trigger_status:
            self.trigger_status_label.setText(f'{trigger_detail}: {trigger_status}')
        elif trigger_connected:
            self.trigger_status_label.setText(f'{trigger_detail}: conexión activa.')
        else:
            self.trigger_status_label.setText('Firmware trigger sin verificar.')
        self.connect_laser.setText('Desconectar LSV' if lsv_connected else 'Conectar LSV')
        self.connect_laser.setEnabled(not connection_busy)
        self._update_connection_fields()
        self.trigger_port.setEnabled(
            not trigger_connected and not running and not comparing and not calibrating
        )
        self.connect_trigger.setText(
            'Desconectar Arduino / trigger' if trigger_connected
            else 'Conectar Arduino / trigger'
        )
        self.connect_trigger.setEnabled(not connection_busy)
        self.check_trigger.setEnabled(not running and not comparing and not calibrating)
        self.detect_philips_counter_btn.setEnabled(
            not running and not comparing and not calibrating
        )
        ttl_v1_ready = trigger_connected and self.trigger.mode == 'v1'
        self.manual_trigger_group.setEnabled(
            ttl_v1_ready and not running and not comparing and not calibrating
        )
        self.auxiliary_output_group.setEnabled(
            ttl_v1_ready and not running and not comparing and not calibrating
        )
        self.trigger_timing_calibration_group.setEnabled(
            lsv_connected and ttl_v1_ready and not running and not comparing
            and not calibrating
        )
        if (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning()):
            self.trigger_timing_calibration_group.setEnabled(True)
            for control in (
                self.trigger_timing_target, self.trigger_timing_repetitions,
                self.trigger_timing_apply, self.trigger_timing_calibrate_btn,
            ):
                control.setEnabled(False)
            self.trigger_timing_cancel_btn.setEnabled(True)
        if hasattr(self, 'laser_advanced_content'):
            self.laser_advanced_content.setEnabled(not connection_busy)
        self._update_trigger_buzzer_controls()
        self.calibrate_btn.setEnabled(lsv_connected and not running and not calibrating and not comparing)
        self.read_laser_settings.setEnabled(lsv_connected and not running and not calibrating and not comparing)
        self.apply_laser_settings.setEnabled(lsv_connected and not running and not calibrating and not comparing)
        self.save_laser_flash.setEnabled(lsv_connected and not running and not calibrating and not comparing)
        ttl_v1_ready = trigger_connected and self.trigger.mode == 'v1'
        ready = lsv_connected and (
            not trigger_required or (ttl_v1_ready and trigger_config_ready)
        )
        self.start_btn.setEnabled(ready and not running and not comparing and not calibrating)
        selected_channel_label = ' + '.join(self._selected_trigger_outputs())
        if not selected_channel_label:
            selected_channel_label = 'ninguna salida'
        if trigger_required:
            self.start_btn.setText(f'Iniciar medición + TTL · {selected_channel_label}')
            self.start_btn.setToolTip(
                f'Prepara el LSV y envía TTL por {selected_channel_label} en cada ciclo.'
            )
        else:
            self.start_btn.setText('Iniciar medición')
            self.start_btn.setToolTip('Inicia la adquisición del LSV sin disparo TTL.')
        if not lsv_connected:
            self._note('LSV desconectado. Abre Conexiones para configurar el equipo.')
        elif trigger_required and not ttl_v1_ready:
            self._note(
                'El pulso automático está activado, pero el Arduino TTL V1 no está listo. '
                'Conéctalo o desactiva el envío automático para medir sin pulso.'
            )
        elif trigger_required and two_pulse_interval_missing and self._trigger_duration_sync_active():
            self._note(
                'Para iniciar, reduce la duración de cada pulso por debajo del tiempo objetivo. '
                'La pausa calculada admite hasta 600 s.'
            )
        elif trigger_required and two_pulse_interval_missing:
            self._note(
                'Para iniciar con Dos pulsos, define un intervalo mayor que 0 s. '
                'El intervalo es el tiempo en que ambas salidas permanecen apagadas entre pulsos.'
            )
        elif trigger_required and not trigger_config_ready:
            self._note(
                'No se puede sincronizar el TTL: revisa el tiempo de medición, '
                'el máximo de 600 s por pulso y el intervalo entre pulsos.'
            )
        elif not trigger_connected:
            self._note('LSV conectado. Trigger opcional desconectado; listo para medir sin pulso TTL.')
        elif self.trigger.mode == 'kistler_v2':
            self._note('Kistler Trigger V2 en solo lectura; el LSV puede medir sin pulsos TTL.')
        elif self.trigger_auto_on_start.isChecked():
            self._note(
                f'LSV y Arduino conectados; al pulsar Iniciar se enviará TTL por '
                f'{selected_channel_label} y se grabará sincronizado en cada ciclo.'
            )
        elif self.manual_trigger_starts_measurement.isChecked():
            self._note(
                'El botón Iniciar mide solo con el LSV. «Enviar TTL y medir» inicia '
                'ambos equipos coordinados.'
            )
        else:
            self._note(
                'LSV y Arduino conectados. El trigger está listo, pero no se usará '
                'al pulsar Iniciar medición. Activa «Al iniciar, disparar TTL y grabar '
                'sincronizados» en la sección Trigger para usarlo.'
            )
        self._update_comparison_controls()

    def _reveal_two_pulse_interval(self, *_args):
        if self.trigger_pulse_mode.currentData() != 'two_pulses':
            return
        QtCore.QTimer.singleShot(
            0,
            lambda: self.trigger_ribbon_page.ensureWidgetVisible(
                self.trigger_delay_us, 8, 28,
            ),
        )

    def _update_trigger_buzzer_controls(self):
        v2_read_only = self.trigger.connected and self.trigger.mode == 'kistler_v2'
        running = self.worker is not None and self.worker.isRunning()
        comparing = self.comparison_worker is not None and self.comparison_worker.isRunning()
        calibrating = (
            (self.calibration_worker is not None and self.calibration_worker.isRunning())
            or (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning())
        )
        enabled = not v2_read_only and not running and not comparing and not calibrating
        self.trigger_buzzer_on_complete.setEnabled(enabled)
        self.trigger_buzzer_duration.setEnabled(
            enabled and self.trigger_buzzer_on_complete.isChecked()
        )
        self._update_trigger_pulse_controls()

    def _update_trigger_pulse_controls(self, *_args):
        v2_read_only = self.trigger.connected and self.trigger.mode == 'kistler_v2'
        running = self.worker is not None and self.worker.isRunning()
        comparing = self.comparison_worker is not None and self.comparison_worker.isRunning()
        calibrating = (
            (self.calibration_worker is not None and self.calibration_worker.isRunning())
            or (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning())
        )
        options_enabled = not running and not comparing and not calibrating
        enabled = not v2_read_only and options_enabled
        two_pulses = self.trigger_pulse_mode.currentData() == 'two_pulses'
        ttl_v1_ready = self.trigger.connected and self.trigger.mode == 'v1'
        sync_active = self._trigger_duration_sync_active()
        use_trigger_for_measurement = (
            self.trigger_auto_on_start.isChecked()
            or self.manual_trigger_starts_measurement.isChecked()
        )
        effective_width_us = self._effective_trigger_pulse_microseconds(
            use_trigger_for_measurement
        )
        width_ready = self.trigger_pulse_width.value() > 0
        effective_width_ready = 0 < effective_width_us <= 600_000_000
        effective_interval_us = self._effective_trigger_interval_microseconds()
        interval_ready = (
            not two_pulses
            or 0 < effective_interval_us <= 600_000_000
        )
        sync_valid = not sync_active or (effective_width_ready and interval_ready)
        manual_only_while_auto_syncs = (
            self.trigger_auto_on_start.isChecked()
            and sync_active
            and not self.manual_trigger_starts_measurement.isChecked()
        )
        measurement_ready = (
            not self.manual_trigger_starts_measurement.isChecked()
            or self.laser.connected
        )
        # Estos controles son parámetros de configuración, no acciones físicas.
        # Deben poder editarse aunque el equipo conectado sea de solo lectura;
        # la compatibilidad del hardware solo restringe los botones de disparo.
        self.trigger_pulse_mode.setEnabled(options_enabled)
        self.trigger_pulse_mode.setItemText(
            0, 'Dos pulsos: inicio y final' if sync_active else 'Dos pulsos'
        )
        self.trigger_pulse_mode.setItemText(
            1, 'Mantener activo durante la medición' if sync_active else 'Un pulso mantenido'
        )
        self.trigger_auto_on_start.setEnabled(options_enabled)
        self.trigger_pulse_width.setEnabled(
            options_enabled and (two_pulses or not sync_active)
        )
        self.trigger_auto_duration_display.setVisible(sync_active and not two_pulses)
        self.trigger_pulse_width.setVisible(two_pulses or not sync_active)
        self.trigger_auto_duration_display.setText(
            f'{effective_width_us / 1_000_000:.4f} s'
        )
        self.trigger_auto_duration_display.setToolTip(
            'Valor calculado automáticamente desde el tiempo objetivo de medición.'
        )
        if two_pulses:
            self.trigger_pulse_width_label.setText('Duración de cada pulso')
            self.trigger_pulse_width.setToolTip(
                'Ambos pulsos duran este tiempo. El primero comienza al inicio de la medición; '
                'al iniciar con TTL sincronizado, el segundo comienza al final del tiempo objetivo.'
            )
        if sync_active and not two_pulses:
            if running or comparing or calibrating:
                self.trigger_pulse_width_label.setText(
                    'Duración del pulso (sincronizada; medición activa)'
                )
                self.trigger_pulse_width.setToolTip(
                    'Este valor lo gobierna el tiempo de medición y no se puede cambiar '
                    'durante una adquisición. Pulsa Fin para editar la configuración.'
                )
            else:
                self.trigger_pulse_width_label.setText(
                    'Duración del pulso (automática)'
                )
                duration_description = (
                    f'{self._duration_seconds():g} s, igual al tiempo de medición.'
                )
                self.trigger_pulse_width.setToolTip(
                    f'La duración se calcula automáticamente: {duration_description} '
                    'al iniciar la medición con TTL.'
                )
        elif not two_pulses:
            self.trigger_pulse_width_label.setText(
                'Duración por salida seleccionada'
            )
            self.trigger_pulse_width.setToolTip(
                'Duración de cada pulso en segundos (resolución visible: 0.0001 s). '
                'El valor queda fijo durante una medición; pulsa Fin para cambiarlo.'
            )
        self.manual_trigger_starts_measurement.setEnabled(options_enabled)
        self.manual_trigger_pulse_btn.setEnabled(
            enabled and ttl_v1_ready
            and bool(self._selected_trigger_outputs())
            and (effective_width_ready if sync_active else width_ready)
            and interval_ready and measurement_ready and sync_valid
            and not manual_only_while_auto_syncs
        )
        manual_interval = not (sync_active and two_pulses)
        self.trigger_delay_label.setVisible(two_pulses and manual_interval)
        self.trigger_delay_us.setVisible(two_pulses and manual_interval)
        self.trigger_delay_us.setEnabled(
            options_enabled and two_pulses and manual_interval
        )

        if not self._selected_trigger_outputs():
            status = 'Marca al menos una salida: D12, D10 o la salida auxiliar configurada.'
        elif sync_active and two_pulses and not interval_ready:
            status = (
                'Para mandar el segundo pulso al final, cada pulso debe durar menos que '
                'el tiempo objetivo y la pausa calculada no puede superar 300 s.'
            )
        elif sync_active and two_pulses and not width_ready:
            status = 'Configura una duración mayor que 0 s para cada pulso.'
        elif sync_active and not effective_width_ready:
            status = 'La duración sincronizada supera el máximo de 600 s por pulso.'
        elif manual_only_while_auto_syncs:
            status = (
                'El TTL se sincronizará al pulsar Iniciar. Desactiva el envío automático '
                'si quieres probar el pulso por separado.'
            )
        elif sync_active and two_pulses:
            status = (
                f'Primer pulso al inicio; segundo a los {self._duration_seconds():g} s.'
            )
        elif sync_active:
            status = f'TTL y medición: {self._duration_seconds():g} s, con inicio coordinado.'
        elif two_pulses and not interval_ready:
            status = 'Configura una separación mayor que 0 s entre los dos pulsos.'
        elif not self.trigger.connected:
            status = 'Conecta el Arduino TTL V1 para habilitar el disparo manual.'
        elif self.trigger.mode != 'v1':
            status = 'El trigger detectado es de solo lectura; se requiere firmware Arduino TTL V1.'
        elif not width_ready:
            status = 'Arduino TTL V1 conectado; configura una duración mayor que 0 s.'
        elif not measurement_ready:
            status = (
                'Conecta el LSV para medir con este pulso o desactiva la opción '
                '«Iniciar medición del LSV con este disparo» para enviar solo el trigger.'
            )
        elif running or comparing or calibrating:
            status = 'El pulso manual se habilitará al terminar la adquisición o comparación activa.'
        else:
            selected = ' + '.join(self._selected_trigger_outputs())
            status = f'Arduino TTL V1 listo: al medir se activará {selected}.'
        if running and two_pulses:
            status += ' · Intervalo bloqueado durante la medición; pulsa Fin para editarlo.'
        self.trigger_status_label.setText(status)
        if self.mode_combo.currentData() == 'quantity':
            sync_note = (
                'Por cantidad de muestras no hay un tiempo final fijo; se usan pulsos con '
                'duración manual. El modo mantenido sincronizado requiere medir por tiempo.'
            )
        elif not use_trigger_for_measurement:
            sync_note = (
                f'La sincronización se aplica al usar TTL en '
                f'{" + ".join(self._selected_trigger_outputs())} para iniciar la medición.'
            )
        elif sync_active and not sync_valid:
            sync_note = status
        elif sync_active and two_pulses:
            sync_note = (
                f'Primer pulso al inicio; segundo pulso al cumplirse '
                f'{self._duration_seconds():g} s. Cada pulso dura '
                f'{effective_width_us / 1_000_000:g} s '
                f'({" + ".join(self._selected_trigger_outputs())}).'
            )
        elif sync_active:
            sync_note = (
                f'{" + ".join(self._selected_trigger_outputs())} · pulso mantenido de '
                f'{self._duration_seconds():g} s, '
                'igual que el tiempo objetivo de medición.'
            )
        else:
            sync_note = 'La duración TTL se controla por separado del tiempo de medición.'
        self.trigger_sync_note.setText(sync_note)
        if manual_only_while_auto_syncs:
            self.manual_trigger_pulse_btn.setToolTip(
                'Con el TTL automático sincronizado, usa Iniciar medición para disparar y medir. '
                'Desactiva esa opción para probar el pulso por separado.'
            )
        else:
            self.manual_trigger_pulse_btn.setToolTip(
                'Envía el modo TTL por la salida elegida. Si activas '
                '«Iniciar medición del LSV con este disparo», '
                'el mismo comando sincroniza la adquisición.'
            )
        if self.manual_trigger_starts_measurement.isChecked():
            button_text = 'Enviar TTL y medir'
        elif two_pulses:
            button_text = 'Enviar dos pulsos TTL'
        else:
            button_text = 'Enviar pulso mantenido'
        self.manual_trigger_pulse_btn.setText(button_text)
        if self.trigger_auto_on_start.isChecked():
            selected_outputs = ' + '.join(self._selected_trigger_outputs())
            output_mode = 'dos pulsos' if two_pulses else 'pulso mantenido'
            auto_note = (
                f'Activo: al pulsar Iniciar, el LSV se prepara y luego se envía {output_mode} '
                f'por {selected_outputs} en cada ciclo.'
            )
        else:
            auto_note = (
                'Desactivado: Iniciar mide solo con el LSV. El Arduino no enviará un pulso '
                'automático hasta que actives esta opción.'
            )
        self.trigger_auto_note.setText(auto_note)

    @staticmethod
    def _format_pulse_remaining(seconds):
        seconds = max(0.0, float(seconds))
        whole = int(seconds)
        tenths = int((seconds - whole) * 10)
        return f'{whole // 60:02d}:{whole % 60:02d}.{tenths}'

    def _start_trigger_pulse_countdown(self, event):
        """Show TTL program time from command issue, excluding UI/preflight delay."""
        start_ns = event.get('ack_monotonic_ns') or event.get('command_monotonic_ns')
        duration_s = float(event.get('programmed_duration_s', 0))
        if start_ns is None or duration_s <= 0:
            return
        self._trigger_pulse_deadline = int(start_ns) / 1_000_000_000 + duration_s
        self.trigger_pulse_card.show()
        mode = event.get('mode', self.trigger_pulse_mode.currentData())
        description = 'dos pulsos' if mode == 'two_pulses' else 'pulso mantenido'
        self.trigger_pulse_value.setText(
            f'Arduino aceptó {description}; duración total programada '
            f'{self._format_pulse_remaining(duration_s)}. El inicio de adquisición se estima '
            'entre el envío y la respuesta OK del Arduino.'
        )
        self.trigger_pulse_timer.start()
        self._update_trigger_pulse_countdown()

    def _update_trigger_pulse_countdown(self):
        if self._trigger_pulse_deadline is None:
            self.trigger_pulse_timer.stop()
            return
        remaining = self._trigger_pulse_deadline - time.monotonic()
        if remaining <= 0:
            self.trigger_pulse_timer.stop()
            self._trigger_pulse_deadline = None
            self.trigger_pulse_value.setText(
                'Tiempo TTL programado cumplido. La aplicación no lee el estado eléctrico '
                'de los pines; usa «Consultar Arduino» para verificar el firmware.'
            )
            return
        self.trigger_pulse_value.setText(
            f'Tiempo TTL programado restante: {self._format_pulse_remaining(remaining)} '
            '(cuenta del pulso; la adquisición usa el punto medio envío/OK como inicio estimado).'
        )

    def _receive_trigger_outputs_reset(self, result):
        self.trigger_pulse_timer.stop()
        self._trigger_pulse_deadline = None
        if result.get('error'):
            self.trigger_pulse_value.setText(
                f'No se pudo confirmar RESET del Arduino: {result["error"]}. '
                'Verifica el estado con «Consultar Arduino». '
            )
        else:
            self.trigger_pulse_value.setText(
                f'El ciclo cerró las salidas TTL. Respuesta de RESET: '
                f'{result.get("reply") or "sin respuesta"}.'
            )

    def _update_manual_trigger_pulse_label(self, measure_with_pulse):
        if measure_with_pulse:
            self.manual_trigger_pulse_btn.setText('Enviar pulso e medir')
        else:
            self.manual_trigger_pulse_btn.setText('Enviar pulso individual')
        self._update_trigger_pulse_controls()

    @staticmethod
    def _set_connection_badge(label, name, connected, detail=None, optional=False):
        state = 'true' if connected else 'false'
        label.setText(f'{name}: {detail or ("Conectado" if connected else "Desconectado")}')
        optional_state = 'true' if optional else 'false'
        if (label.property('connected') != state
                or label.property('optional') != optional_state):
            label.setProperty('connected', state)
            label.setProperty('optional', optional_state)
            label.style().unpolish(label)
            label.style().polish(label)
        if connected:
            label.setToolTip(f'{name} conectado. Clic para desconectar.')
        elif optional:
            label.setToolTip(f'{name} opcional desconectado. Clic para conectar.')
        else:
            label.setToolTip(f'{name} desconectado. Clic para conectar con los ajustes guardados.')

    def _confirm_hardware(self):
        if getattr(self, '_hardware_confirmed_this_session', False):
            return True
        answer=QtWidgets.QMessageBox.warning(self,'Confirmación de seguridad',
            'Se cambiarán señales físicas de 0/5 V del Arduino (salidas D2-D12 o buzzer D13; '
            'D0/D1 se reservan para comunicación serial). '
            'Verifica el cableado y que los instrumentos estén en un estado seguro y supervisado.\n\n'
            'El pulso y su duración comenzarán después de confirmar; el tiempo de este aviso no cuenta.\n\n'
            '¿Continuar con esta acción de hardware?\n\n'
            'La confirmación se solicitará una sola vez durante esta sesión.',
            QtWidgets.QMessageBox.StandardButton.Yes|QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        confirmed = answer == QtWidgets.QMessageBox.StandardButton.Yes
        if confirmed:
            self._hardware_confirmed_this_session = True
        return confirmed

    def _pulse_duration_microseconds(self):
        return int(round(self.trigger_pulse_width.value() * 1_000_000))

    def _selected_trigger_durations(self, duration_us):
        return (
            duration_us if self.trigger_measure_d12.isChecked() else 0,
            duration_us if self.trigger_measure_d10.isChecked() else 0,
        )

    def _selected_trigger_outputs(self):
        outputs = []
        if self.trigger_measure_d12.isChecked():
            outputs.append('D12')
        if self.trigger_measure_d10.isChecked():
            outputs.append('D10')
        if self.trigger_measure_aux.isChecked():
            pin = self.aux_output_pin.currentData()
            if pin is not None:
                outputs.append(f'D{int(pin)}')
        return outputs

    def _selected_aux_trigger_pin(self):
        if not self.trigger_measure_aux.isChecked():
            return None
        pin = self.aux_output_pin.currentData()
        return int(pin) if pin is not None else None

    def _update_trigger_aux_selection_label(self, *_args):
        pin = self.aux_output_pin.currentData()
        pin_label = f'D{int(pin)}' if pin is not None else 'configurada'
        self.trigger_measure_aux.setText(f'Usar salida auxiliar {pin_label}')

    def _legacy_trigger_channel_selection(self):
        d12 = self.trigger_measure_d12.isChecked()
        d10 = self.trigger_measure_d10.isChecked()
        if d12 and d10:
            return 'both'
        if d12:
            return 'd12'
        if d10:
            return 'd10'
        return 'd7' if self.trigger_measure_aux.isChecked() else 'none'

    def _effective_trigger_pulse_microseconds(self, use_trigger):
        if use_trigger and self.mode_combo.currentData() == 'time':
            if self.trigger_pulse_mode.currentData() == 'two_pulses':
                return self._pulse_duration_microseconds()
            measurement_us = int(round(self._duration_seconds() * 1_000_000))
            return measurement_us
        return self._pulse_duration_microseconds()

    def _trigger_duration_sync_active(self):
        return (
            self.mode_combo.currentData() == 'time'
            and (self.trigger_auto_on_start.isChecked()
                 or self.manual_trigger_starts_measurement.isChecked())
        )

    def _pulse_interval_microseconds(self):
        return int(round(self.trigger_delay_us.value() * 1_000_000))

    def _effective_trigger_interval_microseconds(self):
        if (self.trigger_pulse_mode.currentData() == 'two_pulses'
                and self._trigger_duration_sync_active()):
            measurement_us = int(round(self._duration_seconds() * 1_000_000))
            return max(0, measurement_us - self._pulse_duration_microseconds())
        return self._pulse_interval_microseconds()

    @staticmethod
    def _buzzer_duration_microseconds(widget):
        return int(round(widget.value() * 1_000_000))

    def _connect_lsv(self):
        self._clear_experimental_trigger_timing_correction()
        if self.laser.connected:
            self._stop_lsv_preview()
            self.laser.close()
            self._set_display_velocity(None)
            self._update_connection_mode()
            self._note('LSV desconectado; ya puedes cambiar puerto o baudios.')
            return
        try:
            self._open_lsv_connection()
            self._note('LSV conectado: '+self.connection.currentText())
            self._update_connection_mode()
            self._start_lsv_preview()
            self._save_settings()
        except Exception as exc:
            self._update_connection_mode()
            self._note('Error LSV: '+str(exc))
            self._show_ribbon_page(0)

    def _connect_trigger(self):
        self._clear_experimental_trigger_timing_correction()
        if self.trigger.connected:
            try:
                self.trigger.close()
                self._update_connection_mode()
                self._note('Trigger desconectado; las salidas quedan apagadas.')
            except Exception as exc:
                self._note(f'Error al desconectar el trigger: {exc}')
                self._show_ribbon_page(0)
            return
        try:
            info=self.trigger.connect(self.trigger_port.currentText())
            self._note('Trigger conectado: '+info)
            self._update_connection_mode()
            self._save_settings()
        except Exception as exc:
            self._update_connection_mode()
            self._note('Error de trigger: '+str(exc))
            self._show_ribbon_page(0)

    def _check_arduino(self):
        if self.worker and self.worker.isRunning():
            QtWidgets.QMessageBox.warning(self, 'Trigger', 'No consultar durante una adquisición.');return
        try:
            state = self.trigger.status()
            firmware = 'Kistler Trigger V2' if self.trigger.mode == 'kistler_v2' else 'Arduino TTL V1'
            self.trigger_status_label.setText(f'{firmware}: {state}')
            self._note(firmware + ': ' + state)
            QtWidgets.QMessageBox.information(self, 'Estado Arduino (sin disparo)', state)
        except Exception as exc:
            self._note('Error consultando Arduino: ' + str(exc))
            QtWidgets.QMessageBox.warning(self, 'Arduino', str(exc))

    def _manual_trigger_output(self, pin, high):
        if not self.trigger.connected or self.trigger.mode != 'v1':
            self._note('Las salidas manuales solo están disponibles con Arduino TTL V1 reconocido.')
            return
        if self.worker and self.worker.isRunning():
            self._note('No se puede cambiar una salida manual durante una adquisición.')
            return
        if self.comparison_worker and self.comparison_worker.isRunning():
            self._note('No se puede cambiar una salida manual durante la comparación.')
            return
        if high and not self._confirm_hardware():
            return
        try:
            reply = self.trigger.set_output(pin, high)
            self._note(f'Trigger TTL V1 · D{pin} {"HIGH" if high else "LOW"}: {reply}')
        except Exception as exc:
            self._note(f'Error en salida manual D{pin}: {exc}')
            QtWidgets.QMessageBox.warning(self, 'Salida manual', str(exc))

    def _manual_aux_output(self, high):
        if not self.trigger.connected or self.trigger.mode != 'v1':
            self._note('La salida auxiliar requiere Arduino TTL V1 conectado y actualizado.')
            return
        if any(worker is not None and worker.isRunning() for worker in (
            self.worker, self.comparison_worker, self.calibration_worker,
            self.trigger_timing_calibration_worker,
        )):
            self._note('No se puede cambiar una salida auxiliar durante un proceso activo.')
            return
        if high and not self._confirm_hardware():
            return
        pin = int(self.aux_output_pin.currentData())
        try:
            reply = self.trigger.set_aux_output(pin, high)
            event = {
                'kind': 'manual_aux_output',
                'timestamp': datetime.now().astimezone().isoformat(timespec='milliseconds'),
                'pin': f'D{pin}', 'state': 'HIGH' if high else 'LOW',
                'response': reply,
            }
            journal = self._append_manual_trigger_event(event)
            self._note(f'Salida auxiliar D{pin} {event["state"]}: {reply}. Registrado en {journal}.')
        except Exception as exc:
            self._note(f'Error en salida auxiliar D{pin}: {exc}')
            QtWidgets.QMessageBox.warning(self, 'Salida auxiliar', str(exc))

    def _manual_aux_pulse(self):
        if not self.trigger.connected or self.trigger.mode != 'v1':
            self._note('El pulso auxiliar requiere Arduino TTL V1 conectado y actualizado.')
            return
        if any(worker is not None and worker.isRunning() for worker in (
            self.worker, self.comparison_worker, self.calibration_worker,
        )):
            self._note('No se puede enviar un pulso auxiliar durante un proceso activo.')
            return
        if self._ensure_export_directory() is None or not self._confirm_hardware():
            return
        pin = int(self.aux_output_pin.currentData())
        duration_s = self.aux_output_duration.value()
        duration_us = round(duration_s * 1_000_000)
        event = {
            'kind': 'manual_aux_pulse',
            'timestamp': datetime.now().astimezone().isoformat(timespec='milliseconds'),
            'pin': f'D{pin}', 'duration_s': duration_s,
            'duration_us': duration_us, 'result': 'pending',
        }
        try:
            response = self.trigger.pulse_aux_output(pin, duration_us)
            event.update({'result': 'acknowledged', 'response': response})
            journal = self._append_manual_trigger_event(event)
            self._note(
                f'Pulso auxiliar D{pin} · {duration_s:g} s: {response}. '
                f'Registrado en {journal}.'
            )
        except Exception as exc:
            event.update({'result': 'error', 'error': str(exc)})
            try:
                journal = self._append_manual_trigger_event(event)
                note = f' Evento registrado en {journal}.'
            except OSError as log_error:
                note = f' No se pudo registrar: {log_error}'
            self._note(f'Error en pulso auxiliar D{pin}: {exc}.{note}')
            QtWidgets.QMessageBox.warning(self, 'Pulso auxiliar', str(exc))

    @staticmethod
    def _journal_directory():
        local_data = QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.GenericDataLocation
        )
        return Path(local_data) / 'Monitor LSV' / 'respaldos_jsonl'

    def _append_manual_trigger_event(self, event):
        journal = self._journal_directory() / 'eventos_trigger_manual.jsonl'
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            stream.flush()
        return journal

    def _manual_trigger_pulse(self):
        if self.manual_trigger_starts_measurement.isChecked():
            self._start(manual_trigger_pulse=True)
            return
        if not self.trigger.connected or self.trigger.mode != 'v1':
            self._note('El pulso individual requiere Arduino TTL V1 conectado.')
            return
        if any(worker is not None and worker.isRunning() for worker in (
            self.worker, self.comparison_worker, self.calibration_worker,
        )):
            self._note('No se puede enviar el pulso individual mientras hay un proceso activo.')
            return
        duration_us = self._pulse_duration_microseconds()
        d12_us, d10_us = self._selected_trigger_durations(duration_us)
        selected_outputs = self._selected_trigger_outputs()
        aux_pin = self._selected_aux_trigger_pin()
        pulse_mode = self.trigger_pulse_mode.currentData()
        delay_us = self._pulse_interval_microseconds()
        if duration_us <= 0:
            self._note('Configura una duración mayor que 0 s para enviar el pulso individual.')
            return
        if not selected_outputs:
            self._note('Selecciona al menos una salida para enviar el pulso.')
            return
        if pulse_mode == 'two_pulses' and delay_us <= 0:
            self._note('Configura un intervalo mayor que 0 s para enviar los dos pulsos.')
            return
        if self._ensure_export_directory() is None:
            return
        if not self._confirm_hardware():
            return

        event = {
            'kind': 'manual_trigger_pulse',
            'timestamp': datetime.now().astimezone().isoformat(timespec='milliseconds'),
            'outputs': selected_outputs,
            'duration_us': duration_us,
            'mode': pulse_mode,
            'interval_us': delay_us if pulse_mode == 'two_pulses' else 0,
            'result': 'pending',
        }
        try:
            trigger_kwargs = dict(
                buzzer_on_complete=self.trigger_buzzer_on_complete.isChecked(),
                buzzer_duration_us=self._buzzer_duration_microseconds(
                    self.trigger_buzzer_duration
                ),
                pulse_mode=pulse_mode,
                delay_us=delay_us if pulse_mode == 'two_pulses' else 0,
            )
            if aux_pin is not None:
                trigger_kwargs.update(aux_pin=aux_pin, aux_duration_us=duration_us)
            response = self.trigger.start(d12_us, d10_us, **trigger_kwargs)
            event.update({
                'result': 'acknowledged',
                'response': response,
                'command_monotonic_ns': self.trigger.last_command_monotonic_ns,
                'ack_monotonic_ns': self.trigger.last_ack_monotonic_ns,
            })
            journal = self._append_manual_trigger_event(event)
            programmed_duration_s = duration_us / 1_000_000
            if pulse_mode == 'two_pulses':
                programmed_duration_s = 2 * programmed_duration_s + delay_us / 1_000_000
            self._start_trigger_pulse_countdown({
                'ack_monotonic_ns': self.trigger.last_ack_monotonic_ns,
                'programmed_duration_s': programmed_duration_s,
                'mode': pulse_mode,
            })
            self.trigger_status_label.setText(
                f'Arduino TTL V1 aceptó {pulse_mode}: {" + ".join(selected_outputs)} · '
                f'{duration_us / 1_000_000:g} s por pulso.'
            )
            self._note(
                f'Pulso manual {pulse_mode} · {" + ".join(selected_outputs)} · '
                f'{duration_us / 1_000_000:g} s por pulso · Arduino: {response}. '
                f'Orden registrada en {journal}.'
            )
        except Exception as exc:
            event.update({'result': 'error', 'error': str(exc)})
            try:
                journal = self._append_manual_trigger_event(event)
                journal_note = f' Evento guardado en {journal}.'
            except OSError as log_error:
                journal_note = f' No se pudo guardar el evento: {log_error}'
            self._note(
                f'Error en pulso manual {" + ".join(selected_outputs)}: {exc}.{journal_note}'
            )
            QtWidgets.QMessageBox.warning(self, 'Pulso manual', str(exc))

    def _manual_trigger_beep(self):
        if not self.trigger.connected or self.trigger.mode != 'v1':
            self._note('El buzzer solo está disponible con Arduino TTL V1 reconocido.')
            return
        if not self._confirm_hardware():
            return
        try:
            duration_us = self._buzzer_duration_microseconds(self.manual_buzzer_duration)
            reply = self.trigger.beep(duration_us)
            self._note(
                f'Buzzer D13 · {self.manual_buzzer_duration.value():.6f} s: {reply}'
            )
        except Exception as exc:
            self._note(f'Error probando buzzer: {exc}')
            QtWidgets.QMessageBox.warning(self, 'Buzzer', str(exc))

    def _reset_trigger_outputs(self):
        if not self.trigger.connected or self.trigger.mode != 'v1':
            return
        try:
            reply = self.trigger.stop()
            self._note(f'Trigger TTL V1 · salidas apagadas: {reply}')
            self.trigger_status_label.setText('Arduino TTL V1: salidas apagadas (RESET confirmado).')
        except Exception as exc:
            self._note(f'Error apagando salidas TTL: {exc}')
            QtWidgets.QMessageBox.warning(self, 'Trigger', str(exc))

    def _start(self, *, manual_trigger_pulse=False):
        if self.worker is not None and self.worker.isRunning():return
        if self.comparison_worker is not None and self.comparison_worker.isRunning():
            QtWidgets.QMessageBox.information(self, 'Medición', 'Espera a que termine la comparación LSV / PM 6669.')
            return
        if self.calibration_worker is not None and self.calibration_worker.isRunning():
            QtWidgets.QMessageBox.information(self, 'Medición', 'Espera a que termine la calibración de 100 lecturas.')
            return
        if (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning()):
            QtWidgets.QMessageBox.information(
                self, 'Medición', 'Espera a que termine la calibración experimental del trigger.'
            )
            return
        if not self.laser.connected:
            QtWidgets.QMessageBox.warning(self,'LSV desconectado','Conecta el LSV antes de iniciar.');return
        if manual_trigger_pulse and (not self.trigger.connected or self.trigger.mode != 'v1'):
            QtWidgets.QMessageBox.warning(
                self, 'Trigger TTL V1 requerido',
                'Para medir con el pulso individual conecta un Arduino TTL V1 reconocido.'
            )
            return
        pulse_mode = self.trigger_pulse_mode.currentData()
        trigger_requested = manual_trigger_pulse or self.trigger_auto_on_start.isChecked()
        trigger_width_us = self._effective_trigger_pulse_microseconds(trigger_requested)
        trigger_target_duration_s = None
        if trigger_requested:
            if (pulse_mode != 'two_pulses'
                    and self.mode_combo.currentData() == 'time'):
                trigger_target_duration_s = self._duration_seconds()
            else:
                trigger_target_duration_s = trigger_width_us / 1_000_000
        timing_factor = (
            self._experimental_trigger_factor_for_current_setup()
            if trigger_requested
            else 1.0
        )
        if timing_factor != 1.0:
            trigger_width_us = round(trigger_width_us * timing_factor)
        trigger_interval_us = self._effective_trigger_interval_microseconds()
        if (timing_factor != 1.0 and pulse_mode == 'two_pulses'
                and self._trigger_duration_sync_active()):
            target_duration_us = round(self._duration_seconds() * 1_000_000)
            trigger_interval_us = max(0, target_duration_us - trigger_width_us)
        trigger_d12_us, trigger_d10_us = self._selected_trigger_durations(trigger_width_us)
        trigger_aux_pin = self._selected_aux_trigger_pin()
        trigger_aux_duration_us = trigger_width_us if trigger_aux_pin is not None else 0
        ttl_configured = bool(
            trigger_d12_us or trigger_d10_us or trigger_aux_pin is not None
        )
        if trigger_requested and (not self.trigger.connected or self.trigger.mode != 'v1'):
            QtWidgets.QMessageBox.warning(
                self, 'Arduino TTL V1 requerido',
                'El envío automático de pulsos está activado, pero no hay un Arduino TTL V1 listo. '
                'Desactívalo para medir sin pulso.'
            )
            return
        if trigger_requested and not ttl_configured:
            QtWidgets.QMessageBox.warning(
                self, 'Duración TTL',
                'La duración sincronizada no cabe en la secuencia TTL. Aumenta el tiempo '
                'de medición o reduce la separación entre pulsos.'
            )
            return
        if trigger_requested and trigger_width_us > 600_000_000:
            QtWidgets.QMessageBox.warning(
                self, 'Duración TTL',
                'El Arduino admite hasta 600 s por pulso. Reduce el tiempo de medición '
                'o reduce la duración de cada pulso.'
            )
            return
        if (trigger_requested and pulse_mode == 'two_pulses'
                and not 0 < trigger_interval_us <= 600_000_000):
            QtWidgets.QMessageBox.warning(
                self, 'Intervalo TTL',
                'Para que el segundo pulso caiga al final, la duración de cada pulso debe '
                'ser menor que el tiempo objetivo y la pausa calculada no puede superar 300 s.'
            )
            return
        if (trigger_requested and ttl_configured and self.trigger.connected
                and pulse_mode == 'two_pulses'
                and not trigger_interval_us):
            QtWidgets.QMessageBox.warning(
                self, 'Intervalo TTL',
                'Configura una duración de pulso menor que el tiempo objetivo para dejar '
                'espacio al segundo pulso del final.'
            )
            return
        try:
            actual_length_source = self._parse_lsv_parameters(
                self.laser.query_laser('LEN?TRIGSRC')
            )
            actual_length_source = int(actual_length_source['TRIGSRC'], 0)
            if actual_length_source != self.laser_length_trigger.currentData():
                QtWidgets.QMessageBox.warning(
                    self, 'Configuración LSV pendiente',
                    'La fuente de longitud seleccionada no coincide con el sensor. '
                    'Abre Configuración LSV y pulsa “Aplicar al LSV” antes de medir.'
                )
                return
        except Exception as exc:
            if not self.laser.connected:
                self._update_connection_mode()
                self._note(f'Se perdió la conexión con el LSV: {exc}')
                QtWidgets.QMessageBox.warning(
                    self, 'LSV desconectado',
                    'El láser cerró la conexión y no se pudo recuperar. '
                    'Pulsa el indicador LSV para reconectar antes de medir.'
                )
                return
            QtWidgets.QMessageBox.warning(
                self, 'No se pudo verificar la longitud',
                f'No se pudo leer la fuente de trigger del LSV: {exc}'
            )
            return
        trigger_will_fire = trigger_requested and self.trigger.connected and ttl_configured
        if trigger_requested and self.trigger.mode == 'kistler_v2':
            QtWidgets.QMessageBox.warning(
                self, 'Protocolo Kistler V2',
                'El Arduino respondió como Kistler Trigger V2. Esta versión permite consultar '
                'su estado, pero no enviar pulsos hasta confirmar los comandos de salida del firmware. '
                'Desactiva el envío automático para medir sin pulso Arduino.'
            )
            return
        if trigger_will_fire and not self._confirm_hardware():
            return
        if self.rows and not self.data_exported:
            answer=QtWidgets.QMessageBox.question(self,'Datos pendientes',
                'Hay datos sin exportar. ¿Deseas iniciar una nueva sesión? Se conserva el respaldo JSONL anterior.',
                QtWidgets.QMessageBox.StandardButton.Yes|QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No)
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:return
        self._save_settings()
        acquisition_stages = ()
        stage_reference_reader = None
        stage_reference_device = None
        if self.stage_mode.isChecked():
            try:
                sequence = StageSequence(
                    [AcquisitionStage(**item) for item in self._acquisition_stage_values()],
                    reference_device=self.stage_reference.currentData(),
                )
                stage_reference_reader = self._create_stage_reference_reader()
                acquisition_stages = sequence.stages
                stage_reference_device = sequence.reference_device
            except Exception as exc:
                QtWidgets.QMessageBox.warning(self, 'Etapas incompletas', str(exc))
                return
        length_source = self.laser_length_trigger.currentData()
        length_warning = None
        if length_source == 0:
            length_warning = (
                'La longitud no se controlará con Iniciar/Fin: el LSV está configurado solo para velocidad. '
                'Selecciona Remoto en Configuración LSV y pulsa Aplicar al LSV.'
            )
        elif length_source == 4 and trigger_will_fire:
            length_warning = (
                'La adquisición de velocidad se arma antes del TTL. La longitud Remota del LSV '
                'se inicia con una orden separada y puede quedar ligeramente desfasada del pulso. '
                'Para sincronía física de longitud, configura la fuente Externo y conecta el TTL '
                'a la entrada de trigger del LSV.'
            )
        elif length_source in (1, 2, 3):
            if length_source == 1 and trigger_will_fire:
                length_warning = (
                    'Longitud LSV con trigger externo: la distancia dejará de acumularse cuando '
                    'termine el pulso TTL. Para que Iniciar/Fin controle toda la longitud, '
                    'selecciona «Remoto» en Configuración LSV.'
                )
            else:
                length_warning = (
                    f'La longitud depende de «{self.laser_length_trigger.currentText()}»; '
                    'Iniciar/Fin no la activa. Para controlarla desde el programa, selecciona '
                    '«Remoto» en Configuración LSV y pulsa Aplicar al LSV.'
                )
        self.rows=[];self.final_lengths=[];self.attempts=[];self.table.setRowCount(0);self.data_exported=False
        self.laser_length_events=[]
        self.length_closure_value.setText('Esperando el pulso del LSV.')
        self.counter_rows=[]
        self.quick_table.setRowCount(0)
        self.metric_samples.setText('0')
        self._set_display_velocity()
        self.metric_distance.setText('— m')
        self.metric_cycle.setText('—')
        self.chart.set_rows([])
        if self.full_chart_dialog is not None:
            self.full_chart_dialog.set_data([], self.chart.dark_mode)
        self.remaining_timer.stop()
        self._remaining_deadline = None
        self.remaining_value.setText('—')
        by_quantity = self.mode_combo.currentData() == 'quantity'
        quantity_limit = self.quantity_target.value() if by_quantity else None
        stream_frequency_hz = None
        if self.laser_sampling_mode.currentData() == 'fast':
            requested_hz = self.laser_sample_frequency.value()
            if requested_hz < 4:
                effective_hz = float(requested_hz)
                sample_period = 1.0 / effective_hz
            else:
                divisor = max(1, min(255, round(1024 / requested_hz)))
                effective_hz = 1024 / divisor
                sample_period = 1.0 / effective_hz
                stream_frequency_hz = effective_hz
            if stream_frequency_hz and self.connection.currentText() == 'RS232':
                required_baud = self._required_stream_baudrate(effective_hz)
                configured_baud = int(self.reader_baudrate.currentData())
                if configured_baud < required_baud:
                    QtWidgets.QMessageBox.warning(
                        self, 'Baudios insuficientes',
                        f'Para {effective_hz:.3f} Hz con VELO + CURRLEN, el manual Polytec '
                        f'indica al menos {required_baud} baudios. El puerto está en {configured_baud}. '
                        'Ajusta los baudios del LSV y del adaptador RS232 antes de conectar.'
                    )
                    return
        else:
            sample_period = max(MIN_SERIAL_SAMPLE_PERIOD_SECONDS, self.sampleperiod.value())
        duration_s = (quantity_limit * sample_period + 1 if by_quantity else self._duration_seconds())
        counter_reader = None
        counter_to_m_min_fn = None
        counter_interval_s = 1.2
        if self.philips_counter.connected:
            setup = self.philips_counter.last_setup
            if setup is None:
                # Apply the visible counter settings once so acquisitions can include real readings.
                self._apply_counter_settings()
                setup = self.philips_counter.last_setup
            if setup and not setup.get('triggered'):
                function = str(setup.get('function', self.counter_function.currentData())).upper()
                counter_io_lock = threading.Lock()

                def read_counter(function=function, lock=counter_io_lock):
                    with lock:
                        return self.philips_counter.measure_once(function=function)

                counter_reader = read_counter
                counter_interval_s = float(setup.get('measuring_time_s', 1.0)) + 0.2
                diameter_mm = float(self.comparison_view.roller_diameter_mm.text())
                marks = int(self.comparison_view.encoder_marks.text())

                def convert_counter(reading, function=function,
                                    diameter=diameter_mm, encoder_marks=marks):
                    if function not in ('FREQ A', 'RPM A'):
                        return None
                    return counter_speed_m_min(
                        reading['value'], function, diameter,
                        encoder_marks if function == 'FREQ A' else None,
                    )

                counter_to_m_min_fn = convert_counter
            elif setup and setup.get('triggered'):
                self._note('El contador está en modo Triggered; se omiten sus lecturas automáticas. El LSV puede medir normalmente.')
        stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        journal = self._journal_directory() / f'captura_{stamp}.jsonl'
        self.worker=LsvWorker(self.laser,self.trigger,duration_s=duration_s,
                    cycles=self.cycles.value(), pause_s=self.pause.value(),
                    sample_s=sample_period,time_offset_s=self.offset.value(),
                    autosave=journal,
                    trigger_d12_us=trigger_d12_us,
                    trigger_d10_us=trigger_d10_us,
                    trigger_aux_pin=trigger_aux_pin,
                    trigger_aux_duration_us=trigger_aux_duration_us,
                    trigger_target_duration_s=trigger_target_duration_s,
                    trigger_pulse_mode=pulse_mode,
                    trigger_delay_us=trigger_interval_us,
                    manual_trigger_pulse=manual_trigger_pulse,
                    trigger_auto_on_measurement_start=(
                        self.trigger_auto_on_start.isChecked() and not manual_trigger_pulse
                    ),
                    trigger_buzzer_on_complete=(
                        self.trigger_buzzer_on_complete.isChecked()
                        and trigger_aux_pin is None
                    ),
                    trigger_buzzer_duration_us=self._buzzer_duration_microseconds(
                        self.trigger_buzzer_duration),
                    quantity_limit=quantity_limit,
                    velocity_factor=self.calibration_factor,
                    remote_length=self.laser_length_trigger.currentData() == 4,
                    length_source=length_source,
                    stream_frequency_hz=stream_frequency_hz,
                    stages=acquisition_stages,
                    reference_device=stage_reference_device,
                    reference_reader=stage_reference_reader,
                    counter_reader=counter_reader,
                    counter_to_m_min=counter_to_m_min_fn,
                    counter_interval_s=counter_interval_s)
        self.worker.sample.connect(self._receive)
        self.worker.counter_sample.connect(self._receive_counter)
        self.worker.laser_length_event.connect(self._receive_laser_length_event)
        self.worker.measurement_deadline.connect(self._receive_measurement_deadline)
        self.worker.stage_progress.connect(self._receive_stage_progress)
        self.worker.trigger_pulse_acknowledged.connect(self._start_trigger_pulse_countdown)
        self.worker.trigger_outputs_reset.connect(self._receive_trigger_outputs_reset)
        self.worker.counter_error.connect(self._note)
        self.worker.status.connect(self._note)
        self.worker.error.connect(lambda message:self._note('ERROR: '+message))
        self.worker.completed.connect(self._finished)
        self.worker.finished.connect(self._measurement_worker_exited)
        self.start_btn.setEnabled(False);self.stop_btn.setEnabled(True)
        if acquisition_stages:
            self.stage_progress_card.setProperty('stageState', 'waiting')
            self.stage_progress_value.setText(
                f'Etapa 1 de {len(acquisition_stages)} · esperando la referencia dentro del margen.'
            )
            self._apply_stage_progress_style()
            self.stage_progress_card.show()
        self.connect_trigger.setEnabled(False);self.connect_laser.setEnabled(False)
        self.calibrate_btn.setEnabled(False)
        self.check_trigger.setEnabled(False)
        start_message = (
            'Pulso individual y medición LSV iniciados; respaldo automático: '
            if manual_trigger_pulse else 'Iniciando; respaldo automático: '
        )
        self._note(start_message + str(journal))
        self._stop_lsv_preview()
        self.worker.start()
        self._update_connection_mode()
        self.read_laser_settings.setEnabled(False)
        self.apply_laser_settings.setEnabled(False)
        self.save_laser_flash.setEnabled(False)
        self._update_comparison_controls()
        if length_warning:
            self._note(length_warning)

    def _receive(self,row):
        self._set_connection_badge(self.lsv_indicator, 'LSV', True, 'Leyendo')
        self.rows.append(row)
        # Mantén visibles los KPIs en cada muestra, aunque se limite la frecuencia
        # de repintado de la tabla y la gráfica para no saturar la interfaz.
        self.metric_samples.setText(str(len(self.rows)))
        self._set_display_velocity(row['velocity_m_min'])
        self.metric_distance.setText(f"{row['distance_m']:.4f} m")
        self.metric_cycle.setText(str(row['cycle']))
        now = time.monotonic()
        if now - self._last_sample_ui_update < 0.05:
            return
        self._last_sample_ui_update = now
        self._render_sample(row)

    def _receive_preview_velocity(self, velocity_m_min):
        """Actualiza solo el indicador; las lecturas en reposo no se registran."""
        if velocity_m_min is None:
            self._set_display_velocity(None)
            return
        self._set_display_velocity(float(velocity_m_min) * self.calibration_factor)

    def _start_lsv_preview(self):
        if not self.laser.connected:
            return
        busy_workers = (
            self.worker, self.comparison_worker, self.calibration_worker,
            self.trigger_timing_calibration_worker,
        )
        if any(worker is not None and worker.isRunning() for worker in busy_workers):
            return
        if self.lsv_preview_worker is not None and self.lsv_preview_worker.isRunning():
            return
        self.lsv_preview_worker = LsvPreviewWorker(self.laser, self)
        self.lsv_preview_worker.sample.connect(self._receive_preview_velocity)
        self.lsv_preview_worker.start()

    def _stop_lsv_preview(self):
        worker = self.lsv_preview_worker
        if worker is None or not worker.isRunning():
            return
        worker.request_stop()
        worker.wait(1500)

    def _receive_counter(self, row):
        self.counter_rows.append(row)

    def _receive_laser_length_event(self, event):
        event = dict(event)
        self.laser_length_events.append(event)
        if event.get('state') == 'closed':
            pulse_number = int(event.get('pulse_number', 1))
            expected_count = int(event.get('expected_pulse_count', 1))
            text = f'Pulso {pulse_number}/{expected_count}: '
            observed = event.get('observed_duration_s')
            target = event.get('target_duration_s')
            if observed is None:
                text += 'el LSV cerró, pero no se pudo medir la duración en el flujo.'
            else:
                observed = float(observed)
                text += f'{observed:.3f} s'
                if target is not None:
                    delta = event.get('duration_error_s')
                    text += f' · objetivo {float(target):.3f} s'
                    if delta is not None:
                        text += f' · diferencia {float(delta):+.3f} s'
            resolution = event.get('sample_resolution_ms')
            if resolution is not None:
                text += f' · resolución {float(resolution):.2f} ms'
            self.length_closure_value.setText(text)
        elif event.get('state') == 'reactivated':
            pulse_number = int(event.get('pulse_number', 2))
            expected_count = int(event.get('expected_pulse_count', 2))
            self.length_closure_value.setText(
                f'LSV reactivado para pulso {pulse_number}/{expected_count}; '
                'el cierre anterior fue temporal.'
            )
        else:
            self.length_closure_value.setText(
                'El LSV confirmó el cierre, pero el flujo no permitió medir la duración del pulso.'
            )

    def _render_sample(self, row):
        if self.table.rowCount()>=400:
            self.table.removeRow(0)
        idx=self.table.rowCount();self.table.insertRow(idx)
        vals=[row['cycle'],row['attempt'],row['raw_time_s'],row['time_s'],row['velocity_m_min'],row['distance_m']]
        for i,value in enumerate(vals):
            self.table.setItem(idx,i,QtWidgets.QTableWidgetItem(f'{value:.4f}' if isinstance(value,float) else str(value)))
        self.metric_samples.setText(str(len(self.rows)))
        self._set_display_velocity(row['velocity_m_min'])
        self.metric_distance.setText(f"{row['distance_m']:.4f} m")
        self.metric_cycle.setText(str(row['cycle']))
        if self.quick_table.rowCount() >= 8:
            self.quick_table.removeRow(0)
        quick_index = self.quick_table.rowCount()
        self.quick_table.insertRow(quick_index)
        quick_values = (len(self.rows), row['time_s'], row['velocity_m_min'], row['distance_m'])
        for column, value in enumerate(quick_values):
            text = str(value) if column == 0 else f'{value:.4f}'
            self.quick_table.setItem(quick_index, column, QtWidgets.QTableWidgetItem(text))
        self.chart.set_rows(self.rows)
        if self.full_chart_dialog is not None and self.full_chart_dialog.isVisible():
            self.full_chart_dialog.set_data(self.rows, self.chart.dark_mode)
        self.table.scrollToBottom()
        self._last_rendered_row = row

    def _stop(self):
        if self.worker is not None and self.worker.isRunning():
            self.worker.request_stop()
            self._note('Solicitando parada segura del ensayo...')

    def _handle_trigger_firmware_rejection(self, reason):
        normalized = str(reason).lower()
        if ('firmware del arduino no admite' not in normalized
                and 'err,unknown_cmd' not in normalized):
            return False
        if self.trigger_auto_on_start.isChecked():
            self.trigger_auto_on_start.setChecked(False)
            self._save_settings()
        return True

    def _finished(self, data):
        # on_sample también se ejecuta por señales; reutilizar filas desde hilo no pierde muestras.
        self.rows=list(data.get('rows',[]))
        if self.rows and self.rows[-1] is not self._last_rendered_row:
            self._render_sample(self.rows[-1])
        elif not self.rows:
            self.chart.set_rows(self.rows)
        self.attempts=list(data.get('attempts',[]))
        self.final_lengths=list(data.get('final_lengths',[]))
        self.laser_length_events=list(data.get('laser_length_events', self.laser_length_events))
        self.counter_rows=list(data.get('counter_rows',[]))
        if not self.laser_length_events:
            self.length_closure_value.setText(
                'El LSV no reportó un cambio de longitud activa a inactiva.'
            )
        if self.stage_mode.isChecked() and not self.stage_progress_card.isHidden():
            if data.get('state') == 'completed':
                stage_count = len(self._acquisition_stage_values())
                self.stage_progress_value.setText(
                    f'Secuencia completada: {stage_count} etapas por ciclo.'
                )
                self.stage_progress_card.setProperty('stageState', 'inside')
            else:
                self.stage_progress_value.setText(
                    'Secuencia detenida antes de completar todas las etapas.'
                )
                self.stage_progress_card.setProperty('stageState', 'outside')
            self._apply_stage_progress_style()
        self.remaining_timer.stop()
        self._remaining_deadline = None
        if self.mode_combo.currentData() == 'time':
            self.remaining_value.setText(
                '00:00.0' if data.get('state') == 'completed' else 'Detenida'
            )
        else:
            self.remaining_value.setText('—')
        if self.final_lengths:
            final = self.final_lengths[-1]
            self.metric_distance.setText(f"{final['distance_m']:.4f} m · final")
            self.metric_distance.setToolTip(
                'Longitud final recibida directamente del LSV con GET?VELO,LEN al cerrar la medición; '
                'no se calcula con velocidad y tiempo.'
            )
            if self.quick_table.rowCount() >= 8:
                self.quick_table.removeRow(0)
            index = self.quick_table.rowCount()
            self.quick_table.insertRow(index)
            final_sample_number = len(self.rows) + len(self.final_lengths)
            values = (final_sample_number, final['time_s'], final['velocity_m_min'], final['distance_m'])
            for column, value in enumerate(values):
                text = str(int(value)) if column == 0 else f'{value:.4f}'
                self.quick_table.setItem(index, column, QtWidgets.QTableWidgetItem(text))
            self._note(f"Longitud final del LSV: {final['distance_m']:.4f} m (lectura LEN del sensor).")
        self.start_btn.setEnabled(True);self.stop_btn.setEnabled(False)
        self.calibrate_btn.setEnabled(True)
        self._update_connection_mode()
        failed_attempt = next((attempt for attempt in reversed(self.attempts)
                               if getattr(attempt, 'status', '') == 'Error'), None)
        firmware_rejected = bool(
            failed_attempt
            and self._handle_trigger_firmware_rejection(failed_attempt.reason)
        )
        if failed_attempt:
            if not firmware_rejected:
                if 'ERR,PULSE_TWICE_MASK_AUX_RANGE' in failed_attempt.reason:
                    self._note(
                        'El Arduino rechazó la duración o la separación de los dos pulsos '
                        'con salida auxiliar. Si la configuración es válida, carga en el Uno '
                        'el firmware actualizado de la carpeta arduino.'
                    )
                else:
                    self._note(f"Adquisición pausada: {failed_attempt.reason}. Respaldo: {data.get('autosave')}")
        else:
            self._note(f"Adquisición terminada ({data.get('state')}). Respaldo: {data.get('autosave')}")
        if self.rows:
            self._note('Datos pendientes de exportación en Excel.')
        else:
            self.data_exported=True
        if self.reset_pending:
            self.reset_pending = False
            self._reset_session()
        if firmware_rejected:
            self._note(
                'El Arduino rechazó el modo TTL porque su firmware no reconoce esa orden. '
                'Desactivé el TTL automático para que puedas cambiar el tiempo y medir con el LSV. '
                'Para volver a sincronizar las salidas, carga en el Uno el firmware actualizado.'
            )

    def _update_export_folder_display(self):
        if not hasattr(self, 'export_location_label'):
            return
        folder = str(self.cfg.get('export_directory') or '').strip()
        if folder:
            self.select_folder.setText('Cambiar carpeta')
            self.export_location_label.setText(f'Ubicación: {folder}')
            self.export_location_label.setToolTip(
                f'Los archivos Excel se guardan en:\n{folder}\n\n'
                f'Configuración guardada en:\n{self.cfg.path}'
            )
        else:
            self.select_folder.setText('Elegir carpeta de exportación')
            self.export_location_label.setText('Ubicación no seleccionada')
            self.export_location_label.setToolTip(
                f'Selecciona dónde guardar los archivos Excel. La elección se guardará en:\n'
                f'{self.cfg.path}'
            )

    def _copy_lsv_txt(self):
        from measurement_copy import MeasurementCopyDialog
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            self, 'Carpeta con mediciones TXT', str(self.cfg.get('export_directory') or ''))
        if folder:
            MeasurementCopyDialog(folder, self, txt=True).exec()

    def _copy_measurement_files(self):
        from measurement_copy import MeasurementCopyDialog
        folder = self._ensure_export_directory()
        if folder:
            MeasurementCopyDialog(folder, self).exec()

    def _choose_folder(self):
        configured = str(self.cfg.get('export_directory') or '').strip()
        start_directory = configured if configured and Path(configured).is_dir() else str(APP_ROOT)
        dialog = QtWidgets.QFileDialog(
            self, 'Carpeta para Excel', start_directory,
        )
        dialog.setFileMode(QtWidgets.QFileDialog.FileMode.Directory)
        dialog.setOption(QtWidgets.QFileDialog.Option.ShowDirsOnly, True)
        dialog.setOption(QtWidgets.QFileDialog.Option.DontUseNativeDialog, True)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            chosen = str(Path(dialog.selectedFiles()[0]).expanduser().resolve())
            try:
                folder = prepare_export_directory(chosen)
            except (OSError, ValueError) as exc:
                QtWidgets.QMessageBox.warning(
                    self, 'Carpeta no disponible',
                    f'No se pudo usar esa ubicación:\n{chosen}\n\n{exc}',
                )
                return None
            chosen = str(folder)
            self.cfg.update({'export_directory': chosen})
            self._update_export_folder_display()
            self._save_settings()
            self._note('Carpeta de Excel guardada: ' + chosen)
            return folder
        return None

    def _ensure_export_directory(self):
        configured = str(self.cfg.get('export_directory') or '').strip()
        if not configured:
            return self._choose_folder()
        try:
            return prepare_export_directory(configured)
        except (OSError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(
                self, 'Ubicación de exportación no disponible',
                f'No se puede acceder a la carpeta guardada:\n{configured}\n\n{exc}\n'
                'Elige otra ubicación para continuar.',
            )
            return self._choose_folder()

    def _export(self):
        if self.export_worker is not None:
            return
        if self.worker and self.worker.isRunning():
            QtWidgets.QMessageBox.warning(self,'Sesión activa','Detén la adquisición antes de exportar.');return
        if not self.rows:
            QtWidgets.QMessageBox.information(self,'Exportar','Todavía no hay datos capturados.');return
        export_folder = self._ensure_export_directory()
        if export_folder is None:
            return
        try:
            counter_setup = getattr(self.philips_counter, 'last_setup', None) or {}
            counter_function = str(
                counter_setup.get('function') or self.counter_function.currentData() or 'FREQ A'
            )
            metadata={'Origen':'EQUIPO REAL - VALIDACIÓN PENDIENTE',
                      'Modo de adquisición':'Etapas' if self.stage_mode.isChecked() else 'Ciclos',
                      'Referencia de etapas':self.stage_reference.currentText()
                      if self.stage_mode.isChecked() else 'No aplica',
                      'Unidad de objetivos de etapa':self.stage_unit.currentText()
                      if self.stage_mode.isChecked() else 'No aplica',
                      'Desfase manual (s)':self.offset.value(), 'Divisor DAQ':self.divisor.value(),
                      'Intervalo de lectura (s)':self.sampleperiod.value(),
                      'Intervalo efectivo (s)':getattr(self.worker, 'sample_s', self.sampleperiod.value()),
                      'Ciclos configurados':self.cycles.value(),
                      ('Tiempo estable de aceptación (s)' if self.stage_mode.isChecked()
                       else 'Pausa fija entre ciclos (s)'):self.pause.value(),
                      'Factor de corrección aplicado':self.calibration_factor,
                      'Calibración (100 muestras)':self.last_calibration,
                      'Función de contador equivalente':counter_function,
                      'Diámetro del rodillo (mm)':self.comparison_view.roller_diameter_mm.text().strip(),
                      'Marcas por vuelta':self.comparison_view.encoder_marks.text().strip(),
                      'Fuente de longitud LSV':self.laser_length_trigger.currentText(),
                      'Pulso TTL automático al iniciar':
                          self.trigger_auto_on_start.isChecked(),
                      'Pulso TTL enviado en la sesión':any(
                          isinstance(row, dict) and row.get('trigger_ack')
                          for row in self.rows
                      ),
                      'Firmware trigger':'TTL V1 original, D12/D10 9600 baud',
                      'Importante sincronización':'ACK serial no es timestamp del flanco TTL',
                      'Duración de cada pulso TTL (s)':self.trigger_pulse_width.value(),
                      'Factor experimental temporal TTL':(
                          self._experimental_trigger_factor_for_current_setup()
                          if self.trigger_timing_apply.isChecked() else 1.0
                      ),
                      'Verificación experimental temporal TTL':
                          self.experimental_trigger_calibration,
                      'Salidas TTL de medición':' + '.join(self._selected_trigger_outputs()),
                      'Modo de pulso TTL':self.trigger_pulse_mode.currentData(),
                      'Intervalo entre pulsos TTL (s)':self.trigger_delay_us.value(),
                      'Buzzer al terminar pulso':self.trigger_buzzer_on_complete.isChecked(),
                      'Duración buzzer (s)':self.trigger_buzzer_duration.value()}
            export_name = self.measurement_name.text().strip()
            export_path = named_export_path(export_folder, export_name)
            if export_name:
                metadata['Nombre de medición'] = export_name
            worker = ExcelExportWorker(self,
                self.rows, self.attempts,
                output_directory=export_folder,
                path=export_path,
                metadata=metadata, counter_rows=list(self.counter_rows),
                final_lengths=list(self.final_lengths),
            )
            worker.finished.connect(self._export_finished)
            self.export_worker = worker
            self.export_btn.setEnabled(False)
            self.export_btn.setText('Exportando…')
            worker.start()
        except Exception as exc:
            self._note('Error de exportación: '+str(exc))
            QtWidgets.QMessageBox.critical(self,'Exportación',str(exc))

    def _export_finished(self):
        worker = self.export_worker
        self.export_worker = None
        self.export_btn.setEnabled(True)
        self.export_btn.setText('Exportar Excel')
        worker.deleteLater()
        if worker.error is not None:
            self._note(f'Error de exportación: {worker.error}')
            QtWidgets.QMessageBox.critical(self, 'Exportación', worker.error)
            return
        if self.rows is worker.source_rows and len(self.rows) == len(worker.rows):
            self.data_exported = True
        self._note(f'Excel guardado: {worker.path}')
        QtWidgets.QMessageBox.information(self, 'Exportación lista', f'Guardado en:\n{worker.path}')

    def closeEvent(self,event):
        if self.export_worker is not None:
            event.ignore()
            self._note('Espera a que termine de guardarse el Excel antes de cerrar.')
            return
        if (self.trigger_timing_calibration_worker is not None
                and self.trigger_timing_calibration_worker.isRunning()):
            self.trigger_timing_calibration_worker.request_cancel()
            if not self.trigger_timing_calibration_worker.wait(5000):
                event.ignore()
                QtWidgets.QMessageBox.warning(
                    self, 'Calibración experimental activa',
                    'Se solicitó cancelar y apagar las salidas TTL. '
                    'Espera a que termine de cerrarse el flujo del LSV.'
                )
                return
        if self.comparison_worker and self.comparison_worker.isRunning():
            self.comparison_worker.request_stop()
            if not self.comparison_worker.wait(7000):
                event.ignore()
                QtWidgets.QMessageBox.warning(
                    self, 'Comparación activa',
                    'El PM 6669 sigue terminando su lectura actual; prueba cerrar después.'
                )
                return
        if self.worker and self.worker.isRunning():
            self.worker.request_stop()
            if not self.worker.wait(5000):
                event.ignore()
                QtWidgets.QMessageBox.warning(self,'Adquisición activa','La lectura sigue deteniéndose; prueba cerrar después.');return
        if self.calibration_worker and self.calibration_worker.isRunning():
            if not self.calibration_worker.wait(5000):
                event.ignore()
                QtWidgets.QMessageBox.warning(self, 'Calibración activa', 'La calibración sigue leyendo el LSV; prueba cerrar después.')
                return
        self._stop_lsv_preview()
        self._save_settings()
        try:self.trigger.close()
        except Exception:pass
        try:self.laser.close()
        except Exception:pass
        try:self.philips_counter.close()
        except Exception:pass
        event.accept()


def run():
    app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window=Window();window.show()
    return app.exec()

if __name__=='__main__':
    raise SystemExit(run())
