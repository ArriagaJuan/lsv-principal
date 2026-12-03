"""Exportación Excel de ciclos e intentos.

Reconstruido a partir de cuadros de exporter.py; detalles de estilo y algunas
cabeceras no son literales. Se preservan tiempo crudo y tiempo alineado.
"""
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import fmean, stdev
import os
import re
import tempfile

LEGACY_HEADERS = ("Ciclo", "Tiempo (s)", "Velocidad (m/min)", "Distancia LSV (m)")
def prepare_export_directory(output_directory=None):
    if output_directory is None or not str(output_directory).strip():
        raise ValueError('Selecciona una carpeta de exportación antes de continuar.')
    folder = Path(output_directory).expanduser()
    if folder.exists() and not folder.is_dir():
        raise ValueError(f"La ruta de guardado no es una carpeta: {folder}")
    folder.mkdir(parents=True, exist_ok=True)
    return folder.resolve()


def new_export_path(output_directory=None):
    folder = prepare_export_directory(output_directory)
    base = folder / f"medicion_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    return _unique_export_path(folder, base.stem)


def named_export_path(output_directory=None, name=None):
    """Crea una ruta segura para un nombre opcional, sin sobrescribir archivos."""
    folder = prepare_export_directory(output_directory)
    name = str(name or '').strip()
    if not name:
        return new_export_path(folder)
    if name.lower().endswith('.xlsx'):
        name = name[:-5]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip().rstrip('.')
    if not stem:
        return new_export_path(folder)
    stem = stem[:180]
    reserved = {'CON', 'PRN', 'AUX', 'NUL'} | {
        f'{prefix}{index}' for prefix in ('COM', 'LPT') for index in range(1, 10)
    }
    if stem.split('.', 1)[0].upper() in reserved:
        stem = f'_{stem}'
    return _unique_export_path(folder, stem)


def _unique_export_path(folder, stem):
    base = folder / f'{stem}.xlsx'
    if not base.exists():
        return base
    for suffix in range(1, 10000):
        candidate = base.with_name(f"{base.stem}_{suffix:02d}{base.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError("No se pudo reservar un nombre único para la exportación")


def _values(row):
    if isinstance(row, dict):
        return (
            int(row.get("cycle", 1)),
            int(row.get("attempt", 1)),
            float(row.get("time_s", row.get("aligned_time_s", 0))),
            float(row.get("raw_time_s", row.get("time_s", 0))),
            float(row.get("velocity_m_min", 0)),
            float(row.get("distance_m", 0)),
        )
    if len(row) == 4:  # formato legado
        return (int(row[0]), 1, float(row[1]), float(row[1]), float(row[2]), float(row[3]))
    if len(row) == 5:
        return (int(row[0]), int(row[1]), float(row[2]), float(row[2]), float(row[3]), float(row[4]))
    return (int(row[0]), int(row[1]), *[float(v) for v in row[2:6]])


def _group(rows):
    grouped = defaultdict(list)
    for row in rows:
        values = _values(row)
        grouped[(values[0], values[1])].append(values)
    return dict(sorted(grouped.items()))


def _format_sheet(sheet):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.dimensions import ColumnDimension
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17365D")
        cell.alignment = Alignment(wrap_text=True)
    for col in range(1, sheet.max_column + 1):
        sheet.column_dimensions[get_column_letter(col)].width = 23 if col > 2 else 14
    for row in sheet.iter_rows(min_row=2, min_col=3):
        for cell in row:
            if isinstance(cell.value, (float, int)):
                cell.number_format = "0.000000"
    # La columna C es el número entero de muestra; los eventos de cierre son texto.
    for row in range(2, sheet.max_row + 1):
        sample_cell = sheet.cell(row, 3)
        if isinstance(sample_cell.value, (float, int)):
            sample_cell.number_format = "0"


def _summary_stats(values):
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return 0, None, None, None, None
    return (
        len(numbers), fmean(numbers), max(numbers), min(numbers),
        stdev(numbers) if len(numbers) > 1 else 0.0,
    )


def _km_h(velocity_m_min):
    return None if velocity_m_min is None else float(velocity_m_min) * 0.06


def _format_summary(sheet, include_counter):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    last_column = sheet.max_column
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_column)
    title = sheet.cell(1, 1)
    title.font = Font(bold=True, size=14, color="FFFFFF")
    title.fill = PatternFill("solid", fgColor="17365D")
    title.alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 28
    for cell in sheet[4]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17365D")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[4].height = 36
    sheet.freeze_panes = "D5"
    sheet.auto_filter.ref = f"A4:{get_column_letter(last_column)}{max(4, sheet.max_row)}"
    widths = (12, 21, 12, 24, 23, 22, 20, 13, 14, 18, 16, 16, 16, 19,
              17, 18, 14, 22, 18, 18, 18, 18, 18, 16)
    if not include_counter:
        widths = widths[:4] + widths[5:14] + widths[21:22]
    for index in range(1, last_column + 1):
        sheet.column_dimensions[get_column_letter(index)].width = widths[index - 1]
    for row in sheet.iter_rows(min_row=5):
        for cell in row:
            if isinstance(cell.value, (float, int)):
                cell.number_format = "0.000000"


def _summary_group_key(row):
    cycle = int(row.get("cycle", 1))
    stage = row.get("stage")
    attempt = int(row.get("attempt", 1))
    return cycle, int(stage) if stage is not None else attempt, stage is not None


def export_records(rows, attempts=None, output_directory=None, metadata=None, path=None,
                   counter_rows=None, final_lengths=None):
    """Guarda en forma atómica; devuelve ruta confirmada del libro.

    No escribe sobre archivos existentes, incluso si se pasa path explícito.
    """
    from openpyxl import Workbook
    rows = list(rows)
    counter_rows = list(counter_rows or [])
    include_counter = bool(counter_rows)
    final_lengths = list(final_lengths or [])
    metadata = dict(metadata or {})
    target = Path(path).expanduser() if path else new_export_path(output_directory)
    if target.exists():
        raise FileExistsError(f"El archivo ya existe: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    overview = wb.active
    overview.title = "Resumen"
    overview.append(["RESUMEN GENERAL DE SESIONES"])
    overview.append([
        "Exportado", datetime.now().isoformat(timespec="seconds"),
        "Dispositivo LSV", "Polytec LSV-2100",
    ] + (["Contador", "Philips PM 6669"] if include_counter else []))
    overview.append([])
    summary_headers = (
        "Sesión", "Nombre", "Etapa", "Dispositivo LSV", "Dispositivo contador",
        "Referencia de etapa", "Objetivo (m/min)", "Margen (%)", "Muestras LSV",
        "Promedio LSV (m/min)", "Máximo LSV (m/min)", "Mínimo LSV (m/min)",
        "Desv. est. LSV (m/min)", "Distancia final LSV (m)", "Lecturas contador",
        "Promedio contador", "Unidad contador", "Promedio contador eq. (m/min)",
        "Máximo contador eq. (m/min)", "Mínimo contador eq. (m/min)",
        "Desv. est. contador eq. (m/min)", "Estado",
    )
    overview.append(summary_headers if include_counter else
                    summary_headers[:4] + summary_headers[5:14] + summary_headers[21:])
    lsv_groups = defaultdict(list)
    for row in rows:
        if isinstance(row, dict):
            lsv_groups[_summary_group_key(row)].append(row)
        else:
            cycle, attempt, _time, _raw, velocity, distance = _values(row)
            lsv_groups[(cycle, attempt, False)].append({
                "cycle": cycle, "attempt": attempt,
                "velocity_m_min": velocity, "distance_m": distance,
            })
    counter_groups = defaultdict(list)
    unassigned_counter_rows = []
    for row in counter_rows:
        # Las lecturas usadas para esperar la estabilidad son referencias de control,
        # no datos tomados durante la ventana de medición de esa etapa.
        if row.get('context') not in (None, '', 'adquisición'):
            continue
        key = _summary_group_key(row) if row.get("cycle") is not None else None
        if key is None or ("stage" not in row and "attempt" not in row):
            unassigned_counter_rows.append(row)
        else:
            counter_groups[key].append(row)
    if len(lsv_groups) == 1 and unassigned_counter_rows:
        counter_groups[next(iter(lsv_groups))].extend(unassigned_counter_rows)
    final_distance_by_attempt = {
        (int(row.get('cycle', 1)), int(row.get('attempt', 1))): float(row['distance_m'])
        for row in final_lengths
    }
    attempt_status = {}
    for result in attempts or []:
        get_value = result.get if isinstance(result, dict) else lambda key, default=None: getattr(result, key, default)
        attempt_status[(int(get_value("cycle", 1)), int(get_value("attempt", 1)))] = str(
            get_value("status", "") or ""
        )
    for key, subset in sorted(lsv_groups.items()):
        cycle, stage_or_attempt, has_stage = key
        first = subset[0]
        velocities = [float(row.get("velocity_m_min", 0)) for row in subset]
        lsv_count, lsv_mean, lsv_max, lsv_min, lsv_std = _summary_stats(velocities)
        stage_label = f"Etapa {stage_or_attempt}" if has_stage else "—"
        objective = first.get("stage_target_m_min") if has_stage else None
        tolerance = first.get("stage_tolerance_percent") if has_stage else None
        reference = {
            "lsv": "LSV", "philips": "Philips PM 6669",
        }.get(first.get("stage_reference_device"), "—")
        counter_subset = counter_groups.get(key, [])
        counter_values = [float(row["value"]) for row in counter_subset]
        raw_count, raw_mean, _raw_max, _raw_min, _raw_std = _summary_stats(counter_values)
        counter_units = sorted({str(row.get("unit", "")) for row in counter_subset if row.get("unit")})
        counter_unit = ", ".join(counter_units) if counter_units else "—"
        equivalent_values = [
            float(row["velocity_m_min"]) for row in counter_subset
            if row.get("velocity_m_min") is not None
        ]
        eq_count, eq_mean, eq_max, eq_min, eq_std = _summary_stats(equivalent_values)
        attempt = int(subset[-1].get('attempt', 1))
        final_distance = final_distance_by_attempt.get(
            (cycle, attempt), float(subset[-1].get("distance_m", 0))
        )
        name = f"Ciclo {cycle} · {stage_label if has_stage else f'Intento {attempt}'}"
        status = attempt_status.get((cycle, attempt), "") or (
            "Completa" if lsv_count else "Sin datos LSV"
        )
        summary_row = (
            cycle, name, stage_label, "Polytec LSV-2100",
            "Philips PM 6669" if counter_subset else "Sin lecturas",
            reference, objective, tolerance, lsv_count, lsv_mean, lsv_max, lsv_min,
            lsv_std, final_distance, raw_count, raw_mean, counter_unit,
            eq_mean, eq_max, eq_min, eq_std,
            status,
        )
        overview.append(summary_row if include_counter else
                        summary_row[:4] + summary_row[5:14] + summary_row[21:])
    _format_summary(overview, include_counter)
    retained_metadata = {
        key: value for key, value in sorted(metadata.items())
        if key not in {
            "Modo de adquisición", "Referencia de etapas",
            "Unidad de objetivos de etapa", "Tiempo estable de aceptación (s)",
            "Pausa fija entre ciclos (s)",
        }
        and (include_counter or key not in {
            "Función de contador equivalente", "Diámetro del rodillo (mm)", "Marcas por vuelta",
        })
    }
    lsv_sheet = wb.create_sheet('LSV', index=1)
    lsv_sheet.append((
        'Ciclo', 'Etapa', 'Muestra', 'Tiempo (s)', 'Velocidad (m/min)',
        'Velocidad (km/h)', 'Distancia LSV (m)', 'Fecha/hora',
    ))
    for sample_number, row in enumerate(rows, start=1):
        values = _values(row)
        timestamp = row.get('acquired_at', '') if isinstance(row, dict) else ''
        if timestamp:
            timestamp = str(timestamp).replace('T', ' ', 1)
        sample_time = row.get('time_s', values[2]) if isinstance(row, dict) else values[2]
        cycle = values[0]
        attempt = values[1]
        stage = row.get('stage') if isinstance(row, dict) else None
        lsv_sheet.append((
            cycle, stage if stage is not None else '', sample_number,
            sample_time, values[4], _km_h(values[4]), values[5], timestamp,
        ))
    _format_sheet(lsv_sheet)
    for column, width in zip('ABCDEFGH', (11, 12, 16, 18, 24, 24, 24, 27)):
        lsv_sheet.column_dimensions[column].width = width
    lsv_sheet['A1'].comment = __import__('openpyxl').comments.Comment(
        'Una fila por muestra recibida del LSV. La longitud consultada al terminar se conserva en Resumen.',
        'Monitor LSV',
    )
    if include_counter:
        counter_sheet = wb.create_sheet('Contador')
        counter_sheet.append((
            'Ciclo', 'Etapa', 'Lectura', 'Tiempo (s)', 'Fecha/hora', 'Valor', 'Unidad',
            'Velocidad equivalente (m/min)', 'Velocidad equivalente (km/h)', 'Función', 'Contexto',
            'Objetivo etapa (m/min)', 'Margen etapa (%)', 'Dispositivo de referencia',
        ))
        for index, row in enumerate(counter_rows, 1):
            timestamp = str(row.get('acquired_at', '')).replace('T', ' ', 1)
            counter_sheet.append((
                row.get('cycle', ''), row.get('stage', ''), row.get('sample', index),
                row.get('time_s'), timestamp, row.get('value'), row.get('unit'),
                row.get('velocity_m_min'), _km_h(row.get('velocity_m_min')),
                row.get('function'), row.get('context', ''),
                row.get('stage_target_m_min'), row.get('stage_tolerance_percent'),
                {'lsv': 'LSV', 'philips': 'Philips PM 6669'}.get(
                    row.get('stage_reference_device'), ''
                ),
            ))
        _format_sheet(counter_sheet)
        counter_sheet['A1'].comment = __import__('openpyxl').comments.Comment(
            'Una fila por lectura real del Philips PM 6669 durante la adquisición. '
            'La velocidad equivalente usa el diámetro y las marcas configuradas cuando la función es FREQ A o RPM A.',
            'Monitor LSV',
        )
    if retained_metadata:
        settings_sheet = wb.create_sheet('Configuración')
        settings_sheet.append(('Parámetro de adquisición', 'Valor'))
        for key, value in retained_metadata.items():
            settings_sheet.append((str(key), str(value)))
        _format_sheet(settings_sheet)
        settings_sheet.freeze_panes = 'A2'
        settings_sheet.column_dimensions['A'].width = 48
        settings_sheet.column_dimensions['B'].width = 68
    handle, tempname = tempfile.mkstemp(prefix="._lsv_", suffix=".xlsx", dir=target.parent)
    os.close(handle)
    try:
        wb.save(tempname)
        os.replace(tempname, target)
    except BaseException:
        try:
            os.remove(tempname)
        except OSError:
            pass
        raise
    return target
