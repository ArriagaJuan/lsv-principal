"""Helpers puros para validar los ajustes que el LSV confirma por lectura."""
import math


def settings_mismatches(expected, actual, *, absolute_tolerance=1e-5):
    """Devuelve claves no confirmadas, tolerando redondeo decimal del protocolo."""
    mismatches = []
    for key, requested in expected.items():
        if key not in actual:
            mismatches.append(f'{key} (sin respuesta)')
            continue
        returned = actual[key]
        if isinstance(requested, (int, float)) and not isinstance(requested, bool):
            try:
                matches = math.isclose(float(requested), float(returned),
                                       rel_tol=0.0, abs_tol=absolute_tolerance)
            except (TypeError, ValueError, OverflowError):
                matches = False
        else:
            matches = requested == returned
        if not matches:
            mismatches.append(f'{key} (solicitado {requested}, leído {returned})')
    return mismatches
