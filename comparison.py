"""Compara el promedio LSV con una lectura de referencia del PM 6669."""
from __future__ import annotations

import math
from statistics import fmean


class ComparisonAverages:
    """Promedia el LSV en bloques de 100 y el PM con media acumulada continua."""
    LSV_BATCH_SIZE = 100

    def __init__(self):
        self.reset()

    def add_lsv_sample(self, value):
        value = _finite_number(value, 'La muestra del LSV')
        self._lsv_samples.append(value)
        if len(self._lsv_samples) < self.LSV_BATCH_SIZE:
            return None
        self.lsv_batch_count += 1
        result = {
            'batch_number': self.lsv_batch_count,
            'average_m_min': fmean(self._lsv_samples),
            'sample_count': self.LSV_BATCH_SIZE,
            'samples': tuple(self._lsv_samples),
        }
        self._lsv_samples.clear()
        return result

    def add_counter_reading(self, value):
        value = _finite_number(value, 'La lectura del PM 6669')
        self.counter_count += 1
        self.counter_average += (value - self.counter_average) / self.counter_count
        return {'count': self.counter_count, 'average': self.counter_average}

    def reset(self):
        self._lsv_samples = []
        self.lsv_batch_count = 0
        self.counter_count = 0
        self.counter_average = 0.0


def compare_averages(lsv_samples, counter_reading, *, counter_to_m_min=1.0,
                     tolerance_percent=1.0):
    """Compara la media LSV con una lectura PM convertida a m/min.

    ``counter_to_m_min`` expresa cuántos m/min equivale una unidad del PM.
    La tolerancia define la franja naranja alrededor de la lectura de referencia.
    """
    lsv_values = _validated_samples(lsv_samples, 'LSV')
    counter_value = _finite_number(counter_reading, 'La lectura del PM 6669')

    factor = _finite_number(counter_to_m_min, 'El factor PM → m/min')
    if factor <= 0:
        raise ValueError('El factor PM → m/min debe ser mayor que cero')
    tolerance = _finite_number(tolerance_percent, 'La tolerancia')
    if tolerance < 0:
        raise ValueError('La tolerancia no puede ser negativa')

    lsv_average = fmean(lsv_values)
    counter_reference = counter_value * factor
    if counter_reference <= 0:
        raise ValueError('La lectura de referencia convertida debe ser mayor que cero')

    difference = lsv_average - counter_reference
    difference_percent = difference / counter_reference * 100.0
    if abs(difference_percent) <= tolerance:
        classification = 'close'
    elif difference > 0:
        classification = 'higher'
    else:
        classification = 'lower'

    return {
        'sample_count': len(lsv_values),
        'lsv_average_m_min': lsv_average,
        'counter_reference_m_min': counter_reference,
        'difference_m_min': difference,
        'difference_percent': difference_percent,
        'tolerance_percent': tolerance,
        'classification': classification,
    }


def _validated_samples(samples, label):
    try:
        values = [float(value) for value in samples]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'Las muestras de {label} deben ser numéricas') from exc
    if not values:
        raise ValueError(f'No hay muestras de {label} para promediar')
    if not all(math.isfinite(value) for value in values):
        raise ValueError(f'Las muestras de {label} deben ser finitas')
    return values


def _finite_number(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'{label} debe ser numérico') from exc
    if not math.isfinite(number):
        raise ValueError(f'{label} debe ser finito')
    return number
