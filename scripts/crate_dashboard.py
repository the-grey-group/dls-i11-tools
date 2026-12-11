# This file was edited with the assistance of an AI model and requires human review from the contributor.
"""Write a single-file HTML dashboard for a beamtime's RO-Crate index.

    python scripts/crate_dashboard.py <beamtime>/beamtime.yaml [-o dashboard.html]

The page shows the crate's hierarchy (sample -> block -> scan), a plot of each
scan, and, for every scan, which metadata the measurement files carry, which
only exist in beamline logs or in our own configuration, and which are missing
altogether. It also checks the crate itself (funding, licence, publisher).

Everything is embedded (the crate, the sidecars, per-scan metadata and a
downsampled copy of every pattern), so the file opens offline. The page can also
open any other `ro-crate-metadata.json`, showing its hierarchy and crate-level
checks only (no plots or per-scan metadata, which need the data folder).

Run `samples`, `scans` and `index` first. Reads the raw `.nxs` files with h5py.
No personal data is embedded: the crate and sidecars hold none, and only
instrument fields are read from the NeXus files.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import ingest_beamtime as ib  # noqa: E402

PLOT_POINTS = 700
HC_KEV_ANGSTROM = 12.398419843


def _b64_uint16(values: np.ndarray) -> tuple[str, float, float]:
    lo, hi = float(np.nanmin(values)), float(np.nanmax(values))
    span = hi - lo or 1.0
    q = np.round((values - lo) / span * 65535).astype("<u2")
    return base64.b64encode(q.tobytes()).decode(), lo, hi


def pattern_summary(xye: Path) -> dict | None:
    """The pattern max-pooled to about PLOT_POINTS points (peaks kept), encoded compactly."""
    try:
        data = np.loadtxt(xye, usecols=(0, 1))
    except (OSError, ValueError):
        return None
    if data.ndim != 2 or len(data) < 2:
        return None
    x, y = data[:, 0], data[:, 1]
    k = max(1, int(np.ceil(len(x) / PLOT_POINTS)))
    n = len(x) // k * k
    xs = x[:n].reshape(-1, k).mean(axis=1)
    ys = y[:n].reshape(-1, k).max(axis=1)
    x64, x0, x1 = _b64_uint16(xs)
    y64, y0, y1 = _b64_uint16(ys)
    return {"x": x64, "x0": x0, "x1": x1, "y": y64, "y0": y0, "y1": y1, "n_raw": int(len(x))}


def _text(h, path):
    if path not in h:
        return None
    v = h[path][()]
    return v.decode() if isinstance(v, bytes) else str(v)


def nexus_metadata(nxs: Path) -> dict:
    """Instrument fields from GDA's raw .nxs (no user fields are read)."""
    import h5py

    out: dict = {}
    try:
        with h5py.File(nxs, "r") as h:
            out["start_time"] = _text(h, "entry/diamond_scan/start_time")
            out["end_time"] = _text(h, "entry/diamond_scan/end_time")
            out["scan_command"] = _text(h, "entry/diamond_scan/scan_command")
            out["script"] = _text(h, "entry/current_script_name")
            if "entry/instrument/mythen_nx/count_time" in h:
                ct = h["entry/instrument/mythen_nx/count_time"][()]
                out["count_time"] = [float(c) for c in np.atleast_1d(ct)]
            for name, path in [
                ("io", "entry/Io/data"),
                ("ring_current", "entry/Ie/ringcurrent"),
                ("energy_keV", "entry/Ie/dcm_energy"),
                ("spos", "entry/Ie/spos"),
            ]:
                if path in h:
                    vals = np.atleast_1d(h[path][()]).astype(float)
                    out[name] = float(vals.sum() if name == "io" else vals.mean())
            sample = h.get("entry/sample")
            out["sample_group_empty"] = sample is None or len(sample) == 0
    except OSError as exc:
        out["error"] = str(exc)
    return out


def reduced_units(nxs: Path) -> str | None:
    import h5py

    try:
        with h5py.File(nxs, "r") as h:
            if "entry/xye/tth" in h:
                u = h["entry/xye/tth"].attrs.get("units")
                return (u.decode() if isinstance(u, bytes) else u) or ""
    except OSError:
        return None
    return None


def F(field, status, value="", sources=(), note=""):
    """A metadata field: status is file | log | config | estimate | missing."""
    return {"field": field, "status": status, "value": value, "sources": list(sources), "note": note}


def scan_fields(bt, scan: str, row: dict, nx: dict, hab: dict | None, files: dict, units: str | None) -> list[dict]:
    fields = []
    matched = (row or {}).get("matched_by", "")
    how, _, src = matched.partition(":")
    sample_src = {
        "log": ("log", f"run-list log ({src})"),
        "vt-log": ("log", f"VT log header ({src})"),
        "gda-position": ("log", "GDA terminal log: robot position, looked up in the sample sheet"),
        "folder": ("estimate", "folder name only"),
    }.get(how, ("missing", ""))
    fields.append(
        F(
            "Sample ID",
            sample_src[0],
            (row or {}).get("sample_id", ""),
            [sample_src[1]] if sample_src[1] else [],
            "Not in the NeXus file (entry/sample is empty)." if nx.get("sample_group_empty") else "",
        )
    )
    pos = (row or {}).get("position", "")
    fields.append(
        F(
            "Carousel position",
            "log" if pos else "missing",
            pos,
            ["run-list log" if how == "log" else "GDA terminal log"] if pos else [],
            "Not in the NeXus file.",
        )
    )
    spos_sources = []
    if nx.get("spos") is not None:
        spos_sources.append(f"NeXus entry/Ie/spos = {nx['spos']:.4g} mm")
    if (row or {}).get("spos"):
        spos_sources.append(f"run-list log = {row['spos']} mm")
    fields.append(F("Position along capillary (spos)", "file" if nx.get("spos") is not None else ("log" if spos_sources else "missing"),
                    f"{nx['spos']:.4g} mm" if nx.get("spos") is not None else (row or {}).get("spos", ""), spos_sources))

    # Temperature
    t_avg, unit = (row or {}).get("T_avg"), (row or {}).get("T_unit") or "K"
    if t_avg:
        val = f"{float(t_avg):.1f} {unit}"
        if row.get("T_start") and row.get("T_end"):
            val += f" ({float(row['T_start']):.1f} → {float(row['T_end']):.1f})"
        fields.append(F("Sample temperature", "log", val, [f"VT log ({src or row.get('series', '')})"],
                        "Not in the NeXus file: the cryostream isn't part of the scan."))
    elif hab:
        fields.append(F("Sample temperature", "estimate", f"≈ {float(hab['T_est_C']):.0f} °C (blower setpoint)",
                        ["reconstructed: " + hab["method"]],
                        "No blower readings were logged; not in the NeXus file."))
    elif (row or {}).get("kind") == "rt":
        fields.append(F("Sample temperature", "estimate", "room temperature (by label)", ["run-list description"],
                        "No temperature was measured or logged."))
    else:
        fields.append(F("Sample temperature", "missing", "", [], "No log, and not in the NeXus file."))

    if nx.get("start_time"):
        fields.append(F("Acquisition time", "file", f"{nx['start_time']} → {(nx.get('end_time') or '')[11:]}",
                        ["NeXus entry/diamond_scan/start_time, end_time"]))
    else:
        fields.append(F("Acquisition time", "log" if (row or {}).get("timestamp") else "missing",
                        (row or {}).get("timestamp", ""), ["scan table (log timestamp)"] if (row or {}).get("timestamp") else []))

    if nx.get("count_time"):
        ct = nx["count_time"]
        total = sum(ct)
        val = f"{len(ct)} × {ct[0]:g} s = {total:g} s"
        note = ""
        if bt.scan_time_s and abs(bt.scan_time_s - total) > 1e-6:
            note = f"beamtime.yaml says {bt.scan_time_s:g} s; the run lists say 10 s."
        fields.append(F("Count time", "file", val, ["NeXus entry/instrument/mythen_nx/count_time (no units attribute)"], note))
    else:
        fields.append(F("Count time", "config" if bt.scan_time_s else "missing", f"{bt.scan_time_s:g} s" if bt.scan_time_s else "",
                        ["beamtime.yaml"] if bt.scan_time_s else []))

    fields.append(F("Incident monitor (Io)", "file" if nx.get("io") is not None else "missing",
                    f"{nx['io']:.0f} counts" if nx.get("io") is not None else "",
                    ["NeXus entry/Io/data", ".dat file"] if nx.get("io") is not None else [],
                    "Known to be the incident monitor only by beamline convention."))
    fields.append(F("Ring current", "file" if nx.get("ring_current") is not None else "missing",
                    f"{nx['ring_current']:.1f} mA" if nx.get("ring_current") is not None else "",
                    ["NeXus entry/Ie/ringcurrent"] if nx.get("ring_current") is not None else []))
    fields.append(F("X-ray energy", "file" if nx.get("energy_keV") else "missing",
                    f"{nx['energy_keV']:g} keV" if nx.get("energy_keV") else "",
                    ["NeXus entry/Ie/dcm_energy (monochromator setpoint)"] if nx.get("energy_keV") else []))
    wl_note = "Not in the NeXus file"
    if nx.get("energy_keV"):
        wl_note += f" (the nominal energy gives {HC_KEV_ANGSTROM / nx['energy_keV']:.5f} Å)"
    fields.append(F("Wavelength (refined)", "config", f"{bt.wavelength} Å", ["beamtime.yaml (from the Si refinement)"],
                    wl_note + "."))
    fields.append(F("Zero error", "config", f"{bt.zero_error_str}°", ["beamtime.yaml"], "Not in any data file."))
    if units is None:
        fields.append(F("2θ units", "estimate", "degrees (assumed)", [], "No reduced NeXus file to check."))
    elif units:
        fields.append(F("2θ units", "file", units, ["reduced NeXus entry/xye/tth@units"]))
    else:
        fields.append(F("2θ units", "estimate", "degrees (assumed)", [], "entry/xye/tth has no units attribute."))
    fields.append(F("Intensity normalisation", "missing", "none applied", [],
                    "The summed pattern is raw counts: not divided by Io, count time or ring current."))
    fields.append(F("Measurement script", "file" if nx.get("script") else "missing",
                    f"{nx.get('script') or ''}  ({nx.get('scan_command') or ''})", ["NeXus entry/current_script_name, scan_command"]))
    fields.append(F("Capillary snapshot", "file" if files.get("snapshot") else "missing",
                    f"{len(files['snapshot'])} image(s)" if files.get("snapshot") else "", ["ISPyB .ispyb/"] if files.get("snapshot") else []))
    fields.append(F("Sample name and composition", "config", "withheld", ["sample sheet (Excel)"],
                    "Only in the sheet; kept out of the index (personal data and consent)."))
    return fields


def build_payload(yaml_path: Path) -> dict:
    bt = ib.read_beamtime_yaml(yaml_path)
    root = bt.root
    crate = json.loads((root / "ro-crate-metadata.json").read_text())
    index = ib.load_index(bt)

    rows = {}
    scans_csv = bt.out_dir / "scans.csv"
    if scans_csv.is_file():
        rows = {r["scan"]: r for r in csv.DictReader(scans_csv.open())}
    hab = {}
    hab_csv = bt.out_dir / "hab_reconstructed_temperatures.csv"
    if hab_csv.is_file():
        hab = {r["scan"]: r for r in csv.DictReader(hab_csv.open())}

    items, scans, patterns = [], {}, {}
    for key, side in sorted(index.items(), key=lambda kv: (not kv[1]["item_id"].endswith("_calibration"), kv[1]["name"])):
        blocks = []
        for block_id in side["display_order"]:
            b = side["blocks_obj"][block_id]
            meta = b.get("metadata") or {}
            ids = []
            for loc in b["file_ids"]:
                xye = root / loc
                scan = xye.name.removesuffix(ib.SUMMED_SUFFIX)
                ids.append(scan)
                if scan in scans:
                    continue
                raw = xye.parent / f"{scan}.nxs"
                nx = nexus_metadata(raw) if raw.is_file() else {}
                reduced = ib.nexus_for_scan(xye, scan)
                snap_dir = root / ".ispyb" / f"{scan}_mythen_nx"
                files = {
                    "pattern": loc,
                    "nexus_raw": raw.relative_to(root).as_posix() if raw.is_file() else None,
                    "nexus_reduced": reduced.relative_to(root).as_posix() if reduced else None,
                    "dat": (xye.parent / f"{scan}.dat").relative_to(root).as_posix() if (xye.parent / f"{scan}.dat").is_file() else None,
                    "detector": next((p.relative_to(root).as_posix() for p in (xye.parent / f"mythen3_{scan}.hdf5", root / f"mythen3_{scan}.hdf5") if p.is_file()), None),
                    "snapshot": [p.relative_to(root).as_posix() for p in sorted(snap_dir.glob("*.jpg")) if not p.stem.endswith("t")] if snap_dir.is_dir() else [],
                }
                row = rows.get(scan)
                units = reduced_units(reduced) if reduced else None
                temp_k = None
                if row and row.get("T_avg"):
                    temp_k = float(row["T_avg"]) + (273.15 if (row.get("T_unit") == "C") else 0)
                elif scan in hab:
                    temp_k = float(hab[scan]["T_est_C"]) + 273.15
                scans[scan] = {
                    "scan": scan,
                    "sample": (row or {}).get("sample_id") or side["name"],
                    "kind": (row or {}).get("kind") or meta.get("kind", ""),
                    "condition": (row or {}).get("condition") or meta.get("condition", ""),
                    "temperature_K": temp_k,
                    "files": files,
                    "fields": scan_fields(bt, scan, row, nx, hab.get(scan), files, units),
                }
                if (p := pattern_summary(xye)) is not None:
                    patterns[scan] = p
            comment = b.get("freeform_comment", "")
            blocks.append(
                {
                    "id": block_id,
                    "title": b.get("title", block_id),
                    "kind": meta.get("kind", ""),
                    "series": meta.get("series", ""),
                    "comment": comment,
                    "scans": ids,
                }
            )
        cap = re.search(r"Capillary [^:<]+: ([^<]+)", " ".join(bl["comment"] for bl in blocks))
        items.append(
            {
                "id": side["item_id"],
                "name": side["name"],
                "description": side.get("description", ""),
                "capillary": cap.group(1) if cap else "",
                "crate_id": f"./{ib.INDEX_DIR}/{side['item_id']}/",
                "blocks": blocks,
            }
        )

    # Patterns on disk that the index doesn't include
    indexed = {s["files"]["pattern"] for s in scans.values()}
    on_disk = []
    for p in sorted(root.rglob(f"*{ib.SUMMED_SUFFIX}")):
        rel = p.relative_to(root)
        if any(part in ib.IGNORED_FOLDERS for part in rel.parts[:-1]):
            continue
        if rel.as_posix() not in indexed:
            on_disk.append(rel.as_posix())

    issues = ""
    issues_md = bt.out_dir / "scan_issues.md"
    if issues_md.is_file():
        issues = issues_md.read_text()

    return {
        "generated_from": yaml_path.name,
        "beamtime": {
            "session": bt.session,
            "date": bt.date,
            "wavelength": bt.wavelength,
            "zero_error": bt.zero_error_str,
            "scan_time_s": bt.scan_time_s,
            "calibration": sorted(bt.calibration),
            "backgrounds": sorted(bt.backgrounds),
        },
        "crate": crate,
        "items": items,
        "scans": scans,
        "patterns": patterns,
        "unindexed": on_disk,
        "issues": issues,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("beamtime_yaml", type=Path)
    ap.add_argument("-o", "--output", type=Path, help="Default: <output_dir>/dashboard.html")
    args = ap.parse_args()
    payload = build_payload(args.beamtime_yaml)
    bt = ib.read_beamtime_yaml(args.beamtime_yaml)
    out = args.output or bt.out_dir / "dashboard.html"
    template = (Path(__file__).parent / "crate_dashboard.html").read_text()
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    out.write_text(template.replace("/*__DATA__*/null", data))
    print(f"Wrote {out} ({out.stat().st_size / 1e6:.1f} MB): {len(payload['items'])} items, "
          f"{len(payload['scans'])} scans, {len(payload['unindexed'])} patterns not in the index")


if __name__ == "__main__":
    main()
