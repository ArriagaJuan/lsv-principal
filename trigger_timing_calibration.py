"""Cálculos puros para la calibración experimental del ancho TTL."""
import math
import statistics


def calcular_duracion_corregida(objetivo_s, comandos_us, observados_s):
    """Devuelve (ancho TTL en µs, razón observada/comandada mediana)."""
    objetivo_s = float(objetivo_s)
    if not math.isfinite(objetivo_s) or objetivo_s <= 0:
        raise ValueError("El tiempo objetivo debe ser finito y mayor que cero.")
    if len(comandos_us) != len(observados_s) or not comandos_us:
        raise ValueError("Se requieren pares de duración y observación.")

    razones = []
    for comando_us, observado_s in zip(comandos_us, observados_s):
        comando_s = float(comando_us) / 1_000_000
        observado_s = float(observado_s)
        if (not math.isfinite(comando_s) or comando_s <= 0
                or not math.isfinite(observado_s) or observado_s <= 0):
            raise ValueError("Las duraciones de calibración deben ser finitas y positivas.")
        razones.append(observado_s / comando_s)

    razon_mediana = statistics.median(razones)
    ancho_corregido_us = round(objetivo_s / razon_mediana * 1_000_000)
    return ancho_corregido_us, razon_mediana
