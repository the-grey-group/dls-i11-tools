# This file was edited with the assistance of an AI model and requires human review from the contributor.
"""Write one NeXus file per in situ (e.g. variable-temperature) powder XRD experiment.

The layout follows the draft `NXoperando_monopd` application definition from
OperaXN (https://github.com/matthewarlopowell/OperaXN), version 1.0.0: one
`NXentry` describing the instrument and sample once, plus one `NXsubentry` per
diffraction pattern (`scan_000001`, ...) holding that pattern and the state of
the sample while it was measured.

OperaXN describes electrochemistry only. Temperature is added here in the same
shape as its voltage fields (draft extension, not yet part of the definition):

- `entry/temperature_programme` (NXnote): the requested programme, like
  `cycling_protocol`;
- `entry/operando_temperature` (NXdata): the temperature record over the whole
  experiment (`time` in seconds from its `start` attribute, `temperature`),
  like `operando_electrochemistry`;
- `SCAN/environment/temperature`, `temperature_min`, `temperature_max`: the
  sample temperature during that acquisition, like `voltage`, `voltage_min`,
  `voltage_max`; plus `temperature_source`, saying where the value came from,
  so a missing or approximate temperature is stated rather than invented.

For viewers, `entry/heatmap` (NXdata, the entry's default plot) holds every
pattern interpolated onto the first pattern's 2θ grid. It duplicates the
per-scan data and is for display only.

This module knows nothing about any beamline: callers pass plain values.

"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

DEFINITION = "NXoperando_monopd"
DEFINITION_VERSION = "1.0.0"
DEFINITION_URL = (
    "https://github.com/matthewarlopowell/OperaXN/blob/main/definitions/NXoperando_monopd.nxdl.xml"
)
TEMPERATURE_EXTENSION = "dls-i11-tools temperature extension (draft) 0.1"


@dataclass
class Pattern:
    """One diffraction acquisition."""

    scan_number: int
    start_time: dt.datetime  # timezone-aware
    end_time: dt.datetime | None
    two_theta: np.ndarray  # degrees
    intensity: np.ndarray
    errors: np.ndarray | None = None
    exposure_time: float | None = None  # seconds
    temperature: float | None = None  # K, average over the acquisition
    temperature_min: float | None = None  # K
    temperature_max: float | None = None  # K
    temperature_source: str = ""  # e.g. "VT log VT43_300_100_500.log"
    source_file: str = ""


@dataclass
class Experiment:
    title: str
    identifier: str  # e.g. the beamtime/session
    sample_name: str  # an ID, never a person
    patterns: list[Pattern]
    instrument_name: str
    source_name: str
    source_type: str = "Synchrotron X-ray Source"
    probe: str = "x-ray"
    wavelength: float | None = None  # Å
    detector: str = ""
    sample_description: str = ""
    programme: dict = field(default_factory=dict)  # e.g. lower_T, upper_T (K), rate, sweeps
    program: str = "dls-i11-tools"
    program_version: str = ""


def _iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="milliseconds")


def _str(group, name: str, value: str, **attrs):
    ds = group.create_dataset(name, data=value)
    for k, v in attrs.items():
        ds.attrs[k] = v
    return ds


def _num(group, name: str, value, units: str | None = None, compress: bool = False, **attrs):
    kwargs = {"compression": "gzip", "compression_opts": 4} if compress else {}
    ds = group.create_dataset(name, data=value, **kwargs)
    if units:
        ds.attrs["units"] = units
    for k, v in attrs.items():
        ds.attrs[k] = v
    return ds


def _group(parent, name: str, nx_class: str, **attrs):
    g = parent.create_group(name, track_order=True)
    g.attrs["NX_class"] = nx_class
    for k, v in attrs.items():
        g.attrs[k] = v
    return g


def write(path: Path, exp: Experiment) -> Path:
    """Write `exp` to `path` (overwriting it) and return the path."""
    import h5py

    patterns = sorted(exp.patterns, key=lambda p: p.start_time)
    if not patterns:
        raise ValueError("No patterns to write")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    now = dt.datetime.now(dt.timezone.utc)
    with h5py.File(tmp, "w", track_order=True) as f:
        f.attrs.update(
            file_name=path.name,
            file_time=_iso(now),
            creator=exp.program,
            NeXus_version="v2024.02",
            HDF5_Version=h5py.version.hdf5_version,
            default="entry",
        )
        entry = _group(f, "entry", "NXentry", default="heatmap")
        _str(entry, "title", exp.title)
        _str(entry, "start_time", _iso(patterns[0].start_time))
        _str(entry, "end_time", _iso(patterns[-1].end_time or patterns[-1].start_time))
        _str(
            entry,
            "definition",
            DEFINITION,
            version=DEFINITION_VERSION,
            URL=DEFINITION_URL,
            extension=TEMPERATURE_EXTENSION,
        )
        _str(entry, "experiment_identifier", exp.identifier)

        process = _group(entry, "process", "NXprocess")
        _str(process, "program", exp.program)
        if exp.program_version:
            _str(process, "version", exp.program_version)
        _str(process, "date", _iso(now))
        _str(process, "data_source", "synchrotron" if "ynchrotron" in exp.source_type else "inhouse")
        # Temperatures are matched to patterns by scan number in the beamline's
        # own logs, on its own clock
        _str(process, "correlation_method", "absolute")
        _num(process, "total_scans", len(patterns))

        instrument = _group(entry, "instrument", "NXinstrument", target="/entry/instrument")
        _str(instrument, "name", exp.instrument_name)
        source = _group(instrument, "source", "NXsource")
        _str(source, "name", exp.source_name)
        _str(source, "type", exp.source_type)
        _str(source, "probe", exp.probe)
        if exp.wavelength:
            crystal = _group(instrument, "crystal", "NXcrystal")
            _num(crystal, "wavelength", float(exp.wavelength), "angstrom")
        if exp.detector:
            detector = _group(instrument, "detector", "NXdetector")
            _str(detector, "description", exp.detector)

        sample = _group(entry, "sample", "NXsample")
        _str(sample, "name", exp.sample_name)
        if exp.sample_description:
            _str(sample, "description", exp.sample_description)

        if exp.programme:
            note = _group(entry, "temperature_programme", "NXnote")
            for key, value in exp.programme.items():
                if value in ("", None):
                    continue
                if isinstance(value, (int, float)) or _is_number(value):
                    _num(note, key, float(value), "K" if key.endswith("_T") else None)
                else:
                    _str(note, key, str(value))

        # The temperature record: each pattern's start and end, where known
        times, temps = [], []
        t0 = patterns[0].start_time
        for p in patterns:
            if p.temperature is None:
                continue
            start = p.temperature_max if p.temperature_min is None else None
            first = p.temperature if start is None else start
            # The beamline logs T before and after each pattern; keep that order
            times.append((p.start_time - t0).total_seconds())
            temps.append(getattr(p, "_t_before", None) or first)
            if p.end_time:
                times.append((p.end_time - t0).total_seconds())
                temps.append(getattr(p, "_t_after", None) or p.temperature)
        if temps:
            record = _group(
                entry, "operando_temperature", "NXdata", signal="temperature", axes="time"
            )
            _num(record, "time", np.asarray(times, float), "s", start=_iso(t0))
            _num(record, "temperature", np.asarray(temps, float), "K")

        # Display copy: every pattern on the first pattern's grid
        grid = np.asarray(patterns[0].two_theta, float)
        matrix = np.vstack(
            [np.interp(grid, p.two_theta, p.intensity, left=np.nan, right=np.nan) for p in patterns]
        ).astype(np.float32)
        heatmap = _group(
            entry,
            "heatmap",
            "NXdata",
            signal="data",
            axes=["scan_index", "polar_angle"],
            auxiliary_signals=[],
        )
        heatmap.attrs["scan_index_indices"] = 0
        heatmap.attrs["polar_angle_indices"] = 1
        _num(heatmap, "data", matrix, "counts", compress=True, interpretation="image")
        _num(heatmap, "polar_angle", grid, "degree")
        _num(heatmap, "scan_index", np.arange(1, len(patterns) + 1))
        _num(heatmap, "scan_number", np.array([p.scan_number for p in patterns]))
        if any(p.temperature is not None for p in patterns):
            _num(
                heatmap,
                "temperature",
                np.array([np.nan if p.temperature is None else p.temperature for p in patterns]),
                "K",
            )

        for i, p in enumerate(patterns, start=1):
            scan = _group(entry, f"scan_{i:06d}", "NXsubentry", scan_number=p.scan_number)
            scan["instrument"] = h5py.SoftLink("/entry/instrument")
            env = _group(scan, "environment", "NXenvironment")
            _str(env, "start_time", _iso(p.start_time))
            if p.end_time:
                _str(env, "end_time", _iso(p.end_time))
            if p.temperature is not None:
                _num(env, "temperature", float(p.temperature), "K")
            if p.temperature_min is not None:
                _num(env, "temperature_min", float(p.temperature_min), "K")
            if p.temperature_max is not None:
                _num(env, "temperature_max", float(p.temperature_max), "K")
            _str(env, "temperature_source", p.temperature_source or "not recorded")
            _str(env, "scan_timestamp", _iso(p.start_time))
            if p.exposure_time:
                _num(env, "exposure_time", float(p.exposure_time), "s")
            data = _group(scan, "data", "NXdata", signal="data", axes="polar_angle")
            if p.source_file:
                data.attrs["oned_source_file"] = p.source_file
            _num(data, "polar_angle", np.asarray(p.two_theta, float), "degree", compress=True)
            _num(data, "data", np.asarray(p.intensity, float), "counts", compress=True)
            if p.errors is not None:
                _num(data, "data_errors", np.asarray(p.errors, float), "counts", compress=True)
    tmp.replace(path)
    return path


def _is_number(value) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False
