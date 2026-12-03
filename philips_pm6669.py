"""Identificación de contadores Philips PM 6669 por GPIB/VISA.

El manual PM 6669 especifica la consulta ``ID?`` (no SCPI ``*IDN?``) y salida
terminada por LF por defecto. La detección no cambia ajustes ni inicia medidas.
"""
import re


_GPIB_INSTRUMENT = re.compile(r'^GPIB\d+::\d+::INSTR$', re.IGNORECASE)
_PM6669_ID = re.compile(r'^PM\s*6669(?:/|\b)', re.IGNORECASE)
_PM6669_ID_OPTIONS = re.compile(r'^PM\s*6669/([0-9])([0-9])([0-9])/([0-9])([0-9])$', re.IGNORECASE)
_MEASUREMENT_VALUE = re.compile(r'[-+]?\d+(?:\.\d*)?(?:[Ee][-+]?\d+)?')
_MEASUREMENT_FUNCTIONS = {
    'FREQ A': 'Hz', 'FREQ B': 'Hz', 'RPM A': 'rpm',
    'PER A': 's', 'WIDTH A': 's', 'PWIDTH A': 's',
}


def describe_identity_options(identity):
    """Decodifica las opciones indicadas en la respuesta PM6669/YZW/MN del manual."""
    match = _PM6669_ID_OPTIONS.fullmatch(str(identity).strip())
    if not match:
        return 'Identidad recibida; el sufijo no coincide con PM6669/YZW/MN.'
    high_frequency, oscillator, interface, firmware, gpib_firmware = match.groups()
    features = [
        'entrada HF 1.3 GHz instalada' if high_frequency == '4'
        else 'versión de entrada estándar (160 MHz)' if high_frequency == '0'
        else f'código de entrada {high_frequency}',
        'base de tiempo MTCXO' if oscillator == '3'
        else 'base de tiempo estándar' if oscillator == '1'
        else f'código de oscilador {oscillator}',
        'interfaz GPIB instalada' if interface == '6'
        else f'código de interfaz {interface}',
        f'firmware del contador {firmware}',
        f'firmware GPIB {gpib_firmware}',
    ]
    return '; '.join(features)


class PhilipsPM6669:
    def __init__(self, resource_manager=None, *, timeout_ms=1200):
        self._rm = resource_manager
        self._owns_rm = resource_manager is None
        self.timeout_ms = int(timeout_ms)
        self.instrument = None
        self.resource_name = None
        self.identity = None
        self.resources_seen = ()
        self.last_setup = None

    @property
    def connected(self):
        return self.instrument is not None

    def _resource_manager(self):
        if self._rm is None:
            try:
                import pyvisa
            except ImportError as exc:
                raise RuntimeError(
                    'Falta PyVISA. Instala las dependencias del programa para detectar GPIB.'
                ) from exc
            self._rm = pyvisa.ResourceManager()
        return self._rm

    def discover(self):
        """Busca recursos GPIB visibles y valida cada uno con la consulta manual ID?."""
        self.close_instrument()
        manager = self._resource_manager()
        resources = manager.list_resources()
        self.resources_seen = tuple(resources)
        for resource_name in resources:
            if not _GPIB_INSTRUMENT.fullmatch(str(resource_name)):
                continue
            instrument = None
            try:
                instrument = manager.open_resource(resource_name)
                instrument.timeout = self.timeout_ms
                instrument.write_termination = '\n'
                instrument.read_termination = '\n'
                identity = str(instrument.query('ID?')).strip()
                if _PM6669_ID.match(identity):
                    self.instrument = instrument
                    self.resource_name = str(resource_name)
                    self.identity = identity
                    return [(self.resource_name, self.identity)]
            except Exception:
                pass
            if instrument is not None:
                try:
                    instrument.close()
                except Exception:
                    pass
        return []

    def close_instrument(self):
        if self.instrument is not None:
            try:
                self.instrument.close()
            finally:
                self.instrument = None
                self.resource_name = None
                self.identity = None
                self.last_setup = None

    def apply_measurement_settings(self, *, function, measuring_time_s,
                                   triggered, timeout_s, output_mode=0):
        """Aplica funciones y modos PM6669 documentados; excluye High-Speed Dump."""
        if not self.connected:
            raise RuntimeError('Contador Philips PM 6669 no conectado')
        function = str(function).strip().upper()
        if function not in _MEASUREMENT_FUNCTIONS:
            raise ValueError(f'Función de medición no admitida: {function}')
        measuring_time_s = float(measuring_time_s)
        if not (measuring_time_s == 0 or 0.01 <= measuring_time_s <= 10):
            raise ValueError('MTIME debe ser 0 (SINGLE) o estar entre 0.01 y 10 segundos')
        timeout_s = float(timeout_s)
        if timeout_s != 0 and not 0.1 <= timeout_s <= 25.5:
            raise ValueError('TOUT debe ser 0 (apagado) o estar entre 0.1 y 25.5 segundos')
        if not triggered and timeout_s != 0:
            raise ValueError('TOUT solo se configura con el modo Triggered; en Free-Run debe ser 0')
        output_mode = int(output_mode)
        if output_mode not in (0, 1, 2, 3):
            raise ValueError('OUTM debe ser 0–3; High-Speed Dump (4) no se habilita desde esta interfaz')
        mtime_text = '0' if measuring_time_s == 0 else f'{measuring_time_s:.2f}'.rstrip('0').rstrip('.')
        tout_text = '0' if timeout_s == 0 else f'{timeout_s:.1f}'
        command = (
            f'{function},TRIG {"ON" if triggered else "OFF"},MTIME {mtime_text},'
            f'TOUT {tout_text},OUTM {output_mode}'
        )
        self.instrument.write(command)
        self.instrument.timeout = max(
            self.timeout_ms, int(max(measuring_time_s, timeout_s) * 1000) + 5000
        )
        self.last_setup = {
            'function': function,
            'measuring_time_s': measuring_time_s,
            'triggered': bool(triggered),
            'timeout_s': timeout_s,
            'output_mode': output_mode,
            'command': command,
        }
        return command

    def measure_once(self, *, function=None):
        """Dispara una medición por GPIB (X/GET) y lee una respuesta normal/corta."""
        if not self.connected:
            raise RuntimeError('Contador Philips PM 6669 no conectado')
        function = str(function or (self.last_setup or {}).get('function', 'FREQ A')).upper()
        if function not in _MEASUREMENT_FUNCTIONS:
            raise ValueError(f'Función de medición no admitida: {function}')
        self.instrument.write('X')
        response = str(self.instrument.read()).strip()
        if re.search(r'\bO\s*\d', response, re.IGNORECASE):
            raise OverflowError(f'El PM 6669 indicó overflow: {response!r}')
        candidates = _MEASUREMENT_VALUE.findall(response)
        if not candidates:
            raise ValueError(f'Respuesta de medición PM 6669 no numérica: {response!r}')
        value = float(candidates[-1])
        return {'function': function, 'value': value,
                'unit': _MEASUREMENT_FUNCTIONS[function], 'raw': response}

    def close(self):
        self.close_instrument()
        if self._owns_rm and self._rm is not None:
            try:
                self._rm.close()
            finally:
                self._rm = None
