"""Persistencia exclusiva de configuración del usuario; no contiene credenciales."""
from pathlib import Path
import json
import sys

# In a PyInstaller build, keep writable settings beside the executable. In
# source mode, keep the existing project-root behavior.
APP_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)

DEFAULTS = {
    "lsv_host": "192.168.1.100",
    "lsv_port": 10001,
    "lsv_daq_mode": 252,
    "lsv_daq_divisor": 16,
    "lsv_average_samples": 100,
    "lsv_reset_accumulator": False,
    "lsv_serial": "",
    "lsv_connection": "TCP",  # TCP o RS232
    "lsv_temperature_source": "Crudo",
    "lsv_temperature_c": 20,
    "reader_port": "COM5",
    "trigger_port": "COM6",
    "trigger_d12_us": 0,
    "trigger_d10_us": 0,
    "trigger_pulse_mode": "hold",
    "trigger_channel_selection": "both",
    "trigger_measure_d12": True,
    "trigger_measure_d10": True,
    "trigger_measure_aux": False,
    "trigger_delay_us": 0,
    "trigger_auto_on_measurement_start": False,
    "trigger_manual_pulse_starts_measurement": False,
    "trigger_buzzer_on_complete": False,
    "trigger_buzzer_duration_us": 5000,
    "manual_buzzer_duration_us": 250000,
    "aux_output_pin": 7,
    "aux_output_duration_s": 1.0,
    "export_directory": "",
    "auto_retry": True,
    "dark_mode": False,
    "measurement_mode": "time",
    "duration_target_s": 20.0,
    "quantity_target": 100,
    "acquisition_cycles": 1,
    "acquisition_pause_s": 3.0,
    "acquisition_stage_mode": False,
    "acquisition_stage_reference": "lsv",
    "acquisition_stage_unit": "m_min",
    "acquisition_stages": [],
    "sample_period_s": 0.5,
    "time_offset_s": 0.0,
    "reference_counter_m_min": 1200.0,
    "comparison_display_unit": "Hz",
    "comparison_linear_source": "FREQ A",
    "comparison_roller_diameter_mm": "400.026",
    "comparison_encoder_marks_per_revolution": "4",
    "comparison_window_size": "Mediano",
    "laser_zero_zone_enabled": False,
    "laser_zero_velocity_limit": 0.0,
    "laser_average_samples": 1,
    "laser_hold_velocity": False,
    "laser_base_unit": 0,
    "laser_hold_time_ms": 100,
    "laser_track_delay_ms": 0,
    "laser_length_trigger_source": 4,
    "laser_sampling_mode": "fast",
    "laser_sample_frequency_hz": 64,
    "laser_serial_baudrate": 9600,
    "laser_length_offset": 0.0,
    "laser_length_interpolation": 0,
    "laser_last_complete_length": False,
    "laser_sync_outputs": False,
    "laser_external_arm": 0,
    "laser_external_logic": 0,
    "laser_external_mode": 1,
    "laser_external_pol1": 1,
    "laser_external_pol2": 1,
}

class ConfigStore:
    def __init__(self, path=None):
        self.path = (
            Path(path).expanduser().resolve()
            if path else APP_ROOT / "config_ligero.json"
        )
        self.data = dict(DEFAULTS)
        if self.path.exists():
            try:
                parsed = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    # Translate channel selection from releases before checkbox-based TTL config.
                    if "trigger_channel_selection" in parsed:
                        legacy = str(parsed["trigger_channel_selection"])
                        migrations = {
                            "trigger_measure_d12": legacy in ("both", "d12"),
                            "trigger_measure_d10": legacy in ("both", "d10"),
                            "trigger_measure_aux": legacy == "d7",
                        }
                        for key, value in migrations.items():
                            if key not in parsed:
                                self.data[key] = value
                    self.data.update({k: v for k, v in parsed.items() if k in DEFAULTS})
            except (OSError, ValueError):
                pass

    def get(self, key, default=None):
        return self.data.get(key, default)

    def update(self, values):
        self.data.update({k: v for k, v in values.items() if k in DEFAULTS})

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)
