"""Conversions for acquisition stage targets, stored internally as m/min."""
import math

from calculos import hz_a_velocidad_m_min, rpm_a_velocidad_m_min


STAGE_UNITS = (
    ('m_min', 'm/min'),
    ('km_h', 'km/h'),
    ('rpm', 'rpm'),
    ('hz', 'Hz'),
)


def stage_value_to_m_min(value, unit, roller_diameter_mm, encoder_marks):
    value = _positive(value, 'El objetivo de etapa')
    unit = _unit(unit)
    if unit == 'm_min':
        return value
    if unit == 'km_h':
        return value * (1000.0 / 60.0)
    diameter_m = _diameter_m(roller_diameter_mm)
    if unit == 'rpm':
        return rpm_a_velocidad_m_min(value, diameter_m)
    marks = _marks(encoder_marks)
    return hz_a_velocidad_m_min(value, diameter_m, marks)


def m_min_to_stage_value(speed_m_min, unit, roller_diameter_mm, encoder_marks):
    speed = _positive(speed_m_min, 'La velocidad lineal')
    unit = _unit(unit)
    if unit == 'm_min':
        return speed
    if unit == 'km_h':
        return speed * (60.0 / 1000.0)
    diameter_m = _diameter_m(roller_diameter_mm)
    rpm = speed / (math.pi * diameter_m)
    if unit == 'rpm':
        return rpm
    return rpm * _marks(encoder_marks) / 60.0


def _unit(unit):
    unit = str(unit).strip().lower()
    if unit not in {key for key, _label in STAGE_UNITS}:
        raise ValueError(f'Unidad de etapa no admitida: {unit!r}.')
    return unit


def _positive(value, label):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'{label} debe ser numérico.') from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f'{label} debe ser finito y mayor que cero.')
    return result


def _diameter_m(value):
    try:
        diameter_mm = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('El diámetro del rodillo debe ser numérico.') from exc
    if not math.isfinite(diameter_mm) or diameter_mm <= 0:
        raise ValueError('El diámetro del rodillo debe ser mayor que cero.')
    return diameter_mm / 1000.0


def _marks(value):
    try:
        marks = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('Las marcas por vuelta deben ser un entero positivo.') from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError('Las marcas por vuelta deben ser un entero positivo.')
    if marks <= 0:
        raise ValueError('Las marcas por vuelta deben ser un entero positivo.')
    return marks
