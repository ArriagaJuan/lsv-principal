"""Reglas de espera y validación para corridas guiadas por velocidad objetivo."""
from dataclasses import dataclass
import math
import threading
import time
from calculos import hz_a_velocidad_m_min, rpm_a_velocidad_m_min


@dataclass(frozen=True)
class AcquisitionStage:
    target_m_min: float
    tolerance_percent: float = 1.0

    def __post_init__(self):
        target = _finite(self.target_m_min, 'El objetivo de etapa')
        tolerance = _finite(self.tolerance_percent, 'La tolerancia de etapa')
        if target <= 0:
            raise ValueError('El objetivo de etapa debe ser mayor que cero.')
        if not 0 <= tolerance <= 100:
            raise ValueError('La tolerancia debe estar entre 0 y 100 %.')
        object.__setattr__(self, 'target_m_min', target)
        object.__setattr__(self, 'tolerance_percent', tolerance)

    @property
    def lower_m_min(self):
        return self.target_m_min * (1.0 - self.tolerance_percent / 100.0)

    @property
    def upper_m_min(self):
        return self.target_m_min * (1.0 + self.tolerance_percent / 100.0)

    def contains(self, reading_m_min):
        reading = _finite(reading_m_min, 'La lectura de referencia')
        return self.lower_m_min <= reading <= self.upper_m_min

    def wait_until_ready(self, read_reference, cancel_event, *, poll_seconds=0.5,
                         on_reading=None, on_progress=None, stable_seconds=0.0):
        """Espera estabilidad continua dentro del margen; Fin interrumpe la espera."""
        poll_seconds = _finite(poll_seconds, 'El intervalo de consulta')
        stable_seconds = _finite(stable_seconds, 'El tiempo estable requerido')
        if poll_seconds < 0:
            raise ValueError('El intervalo de consulta no puede ser negativo.')
        if stable_seconds < 0:
            raise ValueError('El tiempo estable requerido no puede ser negativo.')
        if stable_seconds > 0 and poll_seconds == 0:
            raise ValueError('El intervalo de consulta debe ser positivo al exigir estabilidad.')
        stable_since = None
        while True:
            if cancel_event.is_set():
                raise InterruptedError('Espera de etapa detenida por el usuario.')
            reading = _finite(read_reference(), 'La lectura de referencia')
            if on_reading is not None:
                on_reading(reading)
            now = time.monotonic()
            in_margin = self.contains(reading)
            if in_margin:
                if stable_since is None:
                    stable_since = now
                stable_elapsed = now - stable_since
                stable_remaining = max(0.0, stable_seconds - stable_elapsed)
                if on_progress is not None:
                    on_progress(reading, True, stable_elapsed, stable_remaining)
                if stable_remaining <= 0:
                    return reading
                wait_seconds = min(poll_seconds, stable_remaining)
            else:
                stable_since = None
                if on_progress is not None:
                    on_progress(reading, False, 0.0, stable_seconds)
                wait_seconds = poll_seconds
            if cancel_event.wait(wait_seconds):
                raise InterruptedError('Espera de etapa detenida por el usuario.')


class StageSequence:
    """Lista ordenada de etapas que comparte una sola referencia por corrida."""
    REFERENCE_DEVICES = frozenset({'lsv', 'philips'})

    def __init__(self, stages, *, reference_device):
        reference_device = str(reference_device).strip().lower()
        if reference_device not in self.REFERENCE_DEVICES:
            raise ValueError('El dispositivo de referencia debe ser lsv o philips.')
        self.stages = tuple(
            stage if isinstance(stage, AcquisitionStage) else AcquisitionStage(**stage)
            for stage in stages
        )
        if not self.stages:
            raise ValueError('Agrega al menos una etapa antes de iniciar.')
        self.reference_device = reference_device


def _finite(value, label):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'{label} debe ser numérico.') from exc
    if not math.isfinite(result):
        raise ValueError(f'{label} debe ser finito.')
    return result


def counter_speed_m_min(value, function, roller_diameter_mm, encoder_marks=4):
    """Convierte las funciones Philips útiles como referencia a velocidad lineal."""
    function = str(function).strip().upper()
    diameter_m = _finite(roller_diameter_mm, 'El diámetro del rodillo') / 1000.0
    if diameter_m <= 0:
        raise ValueError('El diámetro del rodillo debe ser mayor que cero.')
    if function == 'FREQ A':
        return hz_a_velocidad_m_min(
            _finite(value, 'La frecuencia del Philips'), diameter_m, int(encoder_marks)
        )
    if function == 'RPM A':
        return rpm_a_velocidad_m_min(_finite(value, 'Las RPM del Philips'), diameter_m)
    raise ValueError('Solo FREQ A y RPM A se convierten a velocidad lineal.')
