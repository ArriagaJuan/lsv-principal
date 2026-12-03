from pathlib import Path
import csv
import io
import math
from datetime import datetime
from html import escape

from openpyxl import load_workbook
from PySide6 import QtCore, QtWidgets


def read_lsv(path, indices=None, expected_headers=None, *, with_format=False):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        if 'LSV' not in book.sheetnames:
            raise ValueError('El archivo no contiene la hoja LSV.')
        rows = book['LSV'].values
        headers = tuple(next(rows, ()))
        if indices is None:
            return headers
        if headers != expected_headers:
            raise ValueError('Las columnas cambiaron. Vuelve a seleccionar el archivo.')
        output = io.StringIO(newline='')
        writer = csv.writer(output, delimiter='\t', lineterminator='\r\n')
        html = io.StringIO() if with_format else None
        if html is not None:
            html.write('<html xmlns:x="urn:schemas-microsoft-com:office:excel"><body><table>')
        for row in rows:
            if all(x is None for x in row):
                continue
            cells = []
            if html is not None:
                html.write('<tr>')
            for i in indices:
                value = row[i]
                cells.append(format(value, '.15g') if isinstance(value, (float, int))
                             else '' if value is None else str(value))
                if html is not None:
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        fmt = '0' if headers[i] in ('Muestra', 'Ciclo', 'Etapa') else '0.000000'
                        html.write(f'<td x:num="{cells[-1]}" style="mso-number-format:\'{fmt}\'">'
                                   f'{format(value, ".0f" if fmt == "0" else ".6f")}</td>')
                    else:
                        html.write(f'<td>{escape(cells[-1])}</td>')
            if html is not None:
                html.write('</tr>')
            writer.writerow(cells)
        if not output.tell():
            raise ValueError('La hoja LSV está vacía.')
        text = output.getvalue()[:-2]
        if html is None:
            return text
        html.write('</table></body></html>')
        return text, html.getvalue()
    finally:
        book.close()


def read_txt(path, indices=None, expected_headers=None, *, with_format=False):
    raw = path.read_bytes()
    encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    try:
        lines = raw.decode(encoding).splitlines()
    except UnicodeDecodeError:
        lines = raw.decode('cp1252').splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.split() == ['Time', 'Velocity', 'Length']), None)
    if start is None or start + 1 >= len(lines):
        raise ValueError('Se esperaban las columnas Time, Velocity y Length.')
    if ''.join(lines[start + 1].split()) != '[][m/min][m]':
        raise ValueError('Este formato requiere velocidad en m/min y longitud en m.')
    headers = ('Fecha/hora', 'Minutos:segundos', 'Tiempo (s)', 'Velocidad (m/min)',
               'Velocidad (km/h)', 'Distancia (m)')
    if indices is None:
        return headers
    samples = []
    for n, line in enumerate(lines[start + 2:], start + 3):
        if not line.strip():
            continue
        try:
            stamp, velocity, length = line.split('\t')
            dt = datetime.fromisoformat(stamp)
            speed, distance = float(velocity) * 0.06, float(length)
            if not all(map(math.isfinite, (speed, distance))):
                raise ValueError
        except ValueError as exc:
            raise ValueError(f'Dato inválido en la línea {n}.') from exc
        seconds = dt.minute * 60 + dt.second + dt.microsecond / 1e6
        samples.append((seconds, speed, distance, stamp, dt.strftime('%M:%S.%f')[:-3], velocity))
    if not samples:
        raise ValueError('El TXT no contiene mediciones.')

    # El primer incremento puede ocurrir antes de que el LSV entregue la
    # primera muestra del nuevo recorrido. No exigir un cero exacto.
    first = 0
    while first + 1 < len(samples) and samples[first + 1][2] == samples[0][2]:
        first += 1
    if first + 1 == len(samples):
        raise ValueError('La distancia permanece constante en todo el archivo.')
    if samples[first + 1][2] < samples[first][2]:
        first += 1
    elif samples[0][2] != 0:
        first = 0

    last = len(samples) - 1
    while last > first and samples[last - 1][2] == samples[last][2]:
        last -= 1
    plain = []
    html = ['<html xmlns:x="urn:schemas-microsoft-com:office:excel"><body><table>']
    formats = (None, None, '0.000', '0.000000', '0.000000', '0.0000000')
    for seconds, speed, distance, stamp, clock, velocity in samples[first:last + 1]:
        values = (stamp, clock, f'{seconds:.3f}', f'{float(velocity):.15g}', f'{speed:.15g}', f'{distance:.15g}')
        plain.append('\t'.join(values[i] for i in indices))
        html.append('<tr>' + ''.join(
            f'<td x:num="{values[i]}" style="mso-number-format:\'{formats[i]}\'">{values[i]}</td>'
            if formats[i] else f'<td x:str>{escape(values[i])}</td>' for i in indices
        ) + '</tr>')
    data = '\r\n'.join(plain)
    return (data, ''.join(html) + '</table></body></html>') if with_format else data


class MeasurementCopyWorker(QtCore.QThread):
    """Prepara la tabla fuera del hilo gráfico para mantener fluida la adquisición."""
    def __init__(self, path, selected_keys, reader, parent=None):
        super().__init__(parent)
        self.path = path
        self.selected_keys = tuple(selected_keys)
        self.reader = reader
        self.data = None
        self.html = None
        self.row_count = 0
        self.error = None

    def run(self):
        try:
            headers = self.reader(self.path)
            keys = MeasurementCopyDialog.column_keys(headers)
            missing = [str(name) for name, occurrence in self.selected_keys
                       if (name, occurrence) not in keys]
            if missing:
                raise ValueError('Faltan columnas seleccionadas: ' + ', '.join(missing))
            self.data, self.html = self.reader(
                self.path, [keys.index(key) for key in self.selected_keys],
                headers, with_format=True,
            )
            self.row_count = self.data.count('\n') + 1 if self.data else 0
        except Exception as exc:
            self.error = str(exc)


class MeasurementCopyDialog(QtWidgets.QDialog):
    def __init__(self, folder, parent=None, *, txt=False):
        super().__init__(parent)
        self.read_file = read_txt if txt else read_lsv
        self.setWindowTitle('Copiar mediciones TXT a Excel' if txt else 'Copiar mediciones a Excel')
        self.resize(720, 420)
        layout = QtWidgets.QVBoxLayout(self)
        location = QtWidgets.QLabel(str(folder))
        location.setWordWrap(True)
        layout.addWidget(location)
        self.picker = QtWidgets.QPushButton()
        menu = QtWidgets.QMenu(self.picker)
        self.choices = {}
        self.active_row = -1
        self.selected_keys = []
        self.picker.setMenu(menu)
        layout.addWidget(self.picker)
        self.selection = QtWidgets.QLabel()
        self.selection.setWordWrap(True)
        layout.addWidget(self.selection)
        pattern = '*.txt' if txt else '*.xlsx'
        files = sorted((p for p in Path(folder).glob(pattern) if p.is_file() and not p.name.startswith('~$')), reverse=True)
        table = QtWidgets.QTableWidget(len(files), 4)
        self.files = files
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        table.setHorizontalHeaderLabels(['Archivo', 'Modificado', 'Estado', 'Acción'])
        table.verticalHeader().hide()
        table.setCornerButtonEnabled(False)
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setStyleSheet('QTableWidget::item:selected { background: #205b88; color: white; }')
        table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(table)
        self.table = table
        self.history = QtCore.QSettings('CENAM', 'MonitorLSV')
        self.buttons = []
        self.copy_worker = None
        self.copy_target = None
        for i, path in enumerate(files):
            table.setItem(i, 0, QtWidgets.QTableWidgetItem(path.name))
            modified = QtWidgets.QTableWidgetItem(self._modified_text(path))
            modified.setToolTip('Hora local de la última modificación del archivo.')
            table.setItem(i, 1, modified)
            key = 'copiados/' + str(path.resolve()) + '/' + str(path.stat().st_mtime_ns)
            state = QtWidgets.QTableWidgetItem('Copiado' if self.history.contains(key) else 'Pendiente')
            table.setItem(i, 2, state)
            button = QtWidgets.QPushButton('Copiar')
            button.setMinimumWidth(78)
            button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            button.setAutoDefault(False)
            button.setDefault(False)
            self.buttons.append(button)
            button.ensurePolished()
            table.setRowHeight(i, button.sizeHint().height() + 6)
            button.clicked.connect(
                lambda _, p=path, s=state, k=key, r=i: self.copy_file(p, s, k, r)
            )
            table.setCellWidget(i, 3, button)
        self.message = QtWidgets.QLabel('Elige un archivo.' if files else f'No hay archivos {pattern} en esta carpeta.')
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        table.currentCellChanged.connect(lambda row, *_: self.select_file(row))
        table.setCurrentCell(-1, -1)
        self.update_selection()
        self.modification_timer = QtCore.QTimer(self)
        self.modification_timer.timeout.connect(self._refresh_modification_times)
        self.modification_timer.start(1000)

    @staticmethod
    def _modified_text(path):
        try:
            return datetime.fromtimestamp(path.stat().st_mtime).astimezone().strftime(
                '%d/%m/%Y %H:%M:%S'
            )
        except OSError:
            return 'No disponible'

    def _refresh_modification_times(self):
        for row, path in enumerate(self.files):
            item = self.table.item(row, 1)
            if item is not None:
                item.setText(self._modified_text(path))

    def select_file(self, row):
        if row == self.active_row:
            return
        self.active_row = row
        self.choices.clear()
        menu = self.picker.menu()
        menu.clear()
        if row >= 0:
            path = self.files[row]
            try:
                self.headers = self.read_file(path)
                self.keys = self.column_keys(self.headers)
                for index, header in enumerate(self.headers):
                    if header is None or not str(header).strip():
                        continue
                    checkbox = QtWidgets.QCheckBox(str(header))
                    checkbox.setChecked(self.keys[index] in self.selected_keys)
                    action = QtWidgets.QWidgetAction(menu)
                    action.setDefaultWidget(checkbox)
                    menu.addAction(action)
                    self.choices[index] = checkbox
                    checkbox.toggled.connect(self.change_selection)
                if self.choices:
                    menu.addSeparator()
                    menu.addAction('Listo', menu.close)
                self.message.setText(path.name if self.choices else 'La hoja LSV no tiene encabezados.')
            except Exception as exc:
                self.message.setText(f'{path.name}: {exc}')
        self.update_selection()

    @staticmethod
    def column_keys(headers):
        return [(name, headers[:i].count(name)) for i, name in enumerate(headers)]

    def change_selection(self):
        self.selected_keys = [self.keys[i] for i, box in self.choices.items() if box.isChecked()]
        self.update_selection()

    def update_selection(self):
        self.picker.setEnabled(bool(self.choices))
        self.picker.setText(f'Seleccionar columnas ({len(self.selected_keys)})')
        self.selection.setText('  ·  '.join(str(name) for name, _ in self.selected_keys)
                               or ('Marca las columnas que quieres copiar.' if self.choices
                                   else 'Selecciona un archivo con mediciones LSV.'))
        for button in self.buttons:
            button.setEnabled(bool(self.selected_keys) and self.copy_worker is None)

    def copy_file(self, path, state, key, row=None):
        if self.copy_worker is not None or not self.selected_keys:
            return
        row = self.files.index(path) if row is None else row
        self.copy_target = (path, state, key, row)
        self.table.setCurrentCell(row, 0)
        self.table.selectRow(row)
        self.copy_worker = MeasurementCopyWorker(
            path, self.selected_keys, self.read_file, self
        )
        self.copy_worker.finished.connect(self._copy_finished)
        self.message.setText(
            f'Preparando {path.name} en segundo plano; la adquisición sigue activa…'
        )
        self.update_selection()
        self.copy_worker.start(QtCore.QThread.Priority.LowPriority)

    def _copy_finished(self):
        worker = self.copy_worker
        if worker is None:
            return
        path, state, key, row = self.copy_target
        if worker.error:
            self.message.setText(f'No se pudo copiar {path.name}. {worker.error}')
        else:
            mime = QtCore.QMimeData()
            mime.setText(worker.data)
            mime.setHtml(worker.html)
            QtWidgets.QApplication.clipboard().setMimeData(mime)
            state.setText('Copiado')
            self.history.setValue(key, True)
            self.message.setText(
                f'{path.name} · {worker.row_count} filas copiadas. Pega con Ctrl+V en Excel.'
            )
        self.copy_worker = None
        self.copy_target = None
        self.table.setCurrentCell(row, 0)
        self.table.selectRow(row)
        worker.deleteLater()
        self.update_selection()

    def closeEvent(self, event):
        if self.copy_worker is not None and self.copy_worker.isRunning():
            self.message.setText('Espera a que termine la copia para cerrar esta ventana.')
            event.ignore()
            return
        super().closeEvent(event)
