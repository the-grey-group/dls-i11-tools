#!/usr/bin/env python
# This file was edited with the assistance of an AI model and requires human review from the contributor.
"""Tools for turning an i11 BAG beamtime folder into datalab entries.

Everything is driven by a `beamtime.yaml` that lives in the beamtime folder
(see the README for the full set of keys). The workflow is split into steps
that can each be re-run and inspected:

1. `samples`: read the (unstructured) sample Excel sheet into a tidy
   `samples.csv`, apply per-capillary overrides and the CRSID -> datalab user
   lookup table, and decide which datalab each sample should go to.
2. `scans`: match every `*_summed_mythen3.xye` on disk to a capillary ID, using
   (in order of preference) the RT scan logs, the GDA terminal log robot
   positions + run lists, and finally the folder name (for VT series).
   Temperatures are attached from the VT logs/cryostream. Writes `scans.csv`.
3. `index`: write `ro-crate-metadata.json` (an RO-Crate in the ELN file
   format) into the beamtime folder, mapping every sample to its scans, VT
   series, temperatures and raw files, ready to go back into the archive.
4. `upload`: create (or reuse) items in each datalab, a beamtime-wide
   collection per datalab and a calibration item holding the Si standard and
   empty capillary backgrounds, attaching the scans listed in the index.
   Dry run unless `--execute` is given.
5. `topas`: write a background-only TOPAS input per scan using the Si
   calibration and the matching empty capillary, optionally running it.

Example:

    python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml samples
    python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml scans
    python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml index
    python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml upload --only-prefix grey
    python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml upload --only-prefix grey --execute

"""

from __future__ import annotations

import datetime as dt
import csv
import fnmatch
import hashlib
import re
import shlex
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# ANSI color codes
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
RESET = "\033[0m"

SUMMED_SUFFIX = "_summed_mythen3.xye"
IGNORED_FOLDERS = {"processed", "processing", "tmp", "spool", "xml", "datalab_ingest"}


def warn(msg: str) -> None:
    print(f"{YELLOW}⚠ {msg}{RESET}")


# Problems found in the input files, collected so they can be written out as a
# to-do list rather than having to be spotted in the terminal output
ISSUES: list[dict] = []


def issue(where: str, problem: str, severity: str = "fix", suggestion: str = "") -> None:
    """Record (and print) a problem with one of the inputs.

    Severity is "fix" (blocks or corrupts an upload), "check" (probably wrong)
    or "info" (worth knowing about).

    """
    ISSUES.append(
        {"severity": severity, "where": where, "problem": problem, "suggestion": suggestion}
    )
    warn(f"{where}: {problem}" + (f" -> {suggestion}" if suggestion else ""))


def write_issues(path: Path, title: str) -> None:
    order = {"fix": 0, "check": 1, "info": 2}
    issues = sorted(ISSUES, key=lambda i: order.get(i["severity"], 3))
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"# {title}", "", f"{len(issues)} issues found.", ""]
    for severity, heading in (("fix", "Must fix"), ("check", "Please check"), ("info", "FYI")):
        rows = [i for i in issues if i["severity"] == severity]
        if not rows:
            continue
        lines += [
            f"## {heading} ({len(rows)})",
            "",
            "| Where | Problem | Suggestion |",
            "|---|---|---|",
        ]
        for i in rows:
            cells = [i["where"], i["problem"], i["suggestion"]]
            lines.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
        lines.append("")
    path.write_text("\n".join(lines))
    print(f"Wrote {len(issues)} issues to {path}")


def error(msg: str) -> None:
    print(f"{RED}✗ {msg}{RESET}")


def ok(msg: str) -> None:
    print(f"{GREEN}✓ {msg}{RESET}")


def norm_id(value) -> str:
    """Normalise a capillary/sample ID for matching.

    Case, whitespace and zero padding insensitive: `vt1`, `VT01` and `VT001` all match.

    """
    if value is None:
        return ""
    return re.sub(r"(?<=[A-Z])0+(?=\d)", "", str(value).strip().upper())


def resolve_id(value: str, known_ids: dict[str, str]) -> tuple[str, str]:
    """Map a logged sample ID onto a sheet ID: `(sheet ID, suffix)`.

    Run lists often re-label a capillary for a repeat or follow-up measurement
    (`VT43_after`, `VT37_2nd`, `RG92r`). If the ID isn't in the sheet but starts
    with one that is, the scan belongs to that sample and the suffix is returned
    so it can be noted. Unknown IDs come back unchanged with no suffix.

    """
    if not value or norm_id(value) in known_ids:
        return known_ids.get(norm_id(value), value), ""
    m = re.match(r"^([A-Za-z]+\d+)(?:[_\- ](\w+)|([A-Za-z]\w*))$", value.strip())
    if m and norm_id(m.group(1)) in known_ids:
        return known_ids[norm_id(m.group(1))], m.group(2) or m.group(3)
    return value, ""


def clean(value) -> str:
    """Collapse whitespace (including non-breaking spaces) in a cell value."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(str(value).split())


def split_ids(value: str) -> list[str]:
    return [v.strip() for v in re.split(r"[;,\s]+", value or "") if v.strip()]


def parse_uncertainty(value) -> float:
    """Parse numbers like `-0.1433(4)` or `0.829054618`_1.2e-06` into a float."""
    if isinstance(value, (int, float)):
        return float(value)
    match = re.match(r"^\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)", str(value))
    if not match:
        raise ValueError(f"Could not parse number from {value!r}")
    return float(match.group(1))


def truthy(value: str) -> bool | None:
    value = clean(value).lower()
    if value in ("y", "yes", "true", "1"):
        return True
    if value in ("n", "no", "false", "0"):
        return False
    return None


# ---------------------------------------------------------------------------
# Beamtime configuration
# ---------------------------------------------------------------------------


@dataclass
class Beamtime:
    root: Path
    session: str
    date: str
    sample_excel: Path | None
    datalabs: dict[str, str]
    group_prefixes: dict[str, str]
    wavelength: float
    zero_error: float
    zero_error_str: str
    backgrounds: dict[str, Path]
    calibration: dict[str, Path]
    users: dict[str, dict]
    overrides_file: Path | None
    out_dir: Path
    collection_id: str
    acknowledgement: str
    celsius_logs: list[str] = field(default_factory=list)
    topas: dict = field(default_factory=dict)
    index: dict = field(default_factory=dict)
    scan_time_s: float | None = None

    @property
    def processing_dir(self) -> Path:
        return self.root / "processing"

    @property
    def index_file(self) -> Path:
        return self.root / "ro-crate-metadata.json"


def _as_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return split_ids(value)
    return [str(v).strip() for v in value if str(v).strip()]


def parse_users(users: dict) -> dict[str, dict]:
    """Parse the `users:` block of the beamtime YAML, keyed by CRSID.

    Each entry may give `name`, `datalab` (a prefix from `datalabs`),
    `account` (datalab person immutable ID(s) to add as creators) and `groups`
    (datalab group ID(s) to share the items with). Accounts and groups may be
    a single string or a list.

    """
    parsed = {}
    for crsid, entry in users.items():
        entry = entry or {}
        if isinstance(entry, str):
            # Shorthand `crsid: grey`
            entry = {"datalab": entry}
        parsed[str(crsid).strip().lower()] = {
            "name": clean(entry.get("name")),
            "datalab_prefix": clean(entry.get("datalab")),
            "creator_ids": _as_list(entry.get("account") or entry.get("accounts")),
            "group_ids": _as_list(entry.get("groups") or entry.get("group")),
        }
    return parsed


def parse_datalabs(data: dict) -> tuple[dict[str, str], dict[str, str]]:
    """Parse the `datalabs:` section into (prefix -> URL, PI group -> prefix).

    Each datalab is keyed by its prefix and gives its `url` and, optionally, the
    `pi_groups` from the Excel sheet (the "Grey | RGXXX" rows) whose samples go
    there by default. A bare URL string is also accepted. The older separate
    `datalab_prefixes` and `group_prefixes` sections are still read.

    """
    urls: dict[str, str] = {}
    group_prefixes: dict[str, str] = {}

    def _add_group(group: str, prefix: str) -> None:
        key = group.strip().lower()
        if key in group_prefixes and group_prefixes[key] != prefix:
            raise ValueError(
                f"PI group {group!r} is listed under both {group_prefixes[key]!r} and {prefix!r}"
            )
        group_prefixes[key] = prefix

    for prefix, entry in (data.get("datalabs") or {}).items():
        if isinstance(entry, str):
            entry = {"url": entry}
        urls[prefix] = entry["url"]
        for group in _as_list(entry.get("pi_groups")):
            _add_group(group, prefix)

    for prefix, url in (data.get("datalab_prefixes") or {}).items():
        urls.setdefault(prefix, url)
    for group, prefix in (data.get("group_prefixes") or {}).items():
        _add_group(group, prefix)

    for group, prefix in group_prefixes.items():
        if prefix not in urls:
            raise ValueError(f"PI group {group!r} points at unknown datalab {prefix!r}")

    def _with_scheme(url: str) -> str:
        if url.startswith(("http://", "https://")):
            return url
        # Local development servers usually don't have TLS
        local = re.match(r"^(localhost|127\.0\.0\.1|0\.0\.0\.0)(:|/|$)", url)
        return f"{'http' if local else 'https'}://{url}"

    urls = {k: _with_scheme(u) for k, u in urls.items()}
    return urls, group_prefixes


def read_beamtime_yaml(beamtime_yaml_path: Path) -> Beamtime:
    """Read the beamtime YAML file into a `Beamtime` config."""
    import yaml

    beamtime_yaml_path = Path(beamtime_yaml_path).resolve()
    root = beamtime_yaml_path.parent
    with open(beamtime_yaml_path) as f:
        data = yaml.safe_load(f)

    def _path(value) -> Path | None:
        return root / value if value else None

    beam = data.get("beam", {})
    session = data["session"]
    zero_error_str = str(beam.get("zero_error", 0))
    datalabs, group_prefixes = parse_datalabs(data)

    return Beamtime(
        root=root,
        session=session,
        date=str(data.get("date", "")),
        sample_excel=_path(data.get("sample_excel")),
        datalabs=datalabs,
        group_prefixes=group_prefixes,
        wavelength=parse_uncertainty(beam["wavelength_angstrom"]),
        zero_error=parse_uncertainty(zero_error_str),
        zero_error_str=zero_error_str,
        backgrounds={k: root / v for k, v in (beam.get("backgrounds") or {}).items()},
        calibration={k: root / v for k, v in (beam.get("calibration") or {}).items()},
        users=parse_users(data.get("users") or {}),
        overrides_file=_path(data.get("overrides_file")),
        out_dir=_path(data.get("output_dir", "datalab_ingest")),
        collection_id=data.get("collection_id", session),
        acknowledgement=data.get(
            "acknowledgement",
            "We acknowledge the i11 beamline at Diamond Light Source, UK, for the synchrotron "
            f"XRD measurements made under BAG proposal ({session.upper()}).",
        ),
        celsius_logs=data.get("temperature_logs_celsius") or [],
        topas=data.get("topas") or {},
        index=data.get("index") or {},
        scan_time_s=float(beam["scan_time_s"]) if beam.get("scan_time_s") else None,
    )


# ---------------------------------------------------------------------------
# Step 1: samples from the Excel sheet
# ---------------------------------------------------------------------------

# Ordered so that more specific patterns win (e.g. "scan length (min)" vs "scan length")
SAMPLE_COLUMNS: dict[str, str] = {
    "group": r"^group",
    "capillary_id": r"capillary\s*id",
    "sample_name": r"^sample name",
    "crsid": r"crsid",
    "composition": r"composition",
    "capillary": r"capillary dia",
    "scan_length_min": r"scan length \(min",
    "scan_length_s": r"scan length \(sec",
    "transmission": r"transmission",
    "notes": r"^notes",
    "consent": r"consent",
    "upper_T_K": r"upper t",
    "lower_T_K": r"lower t",
    "sweep_rate_K_min": r"sweep rate",
    "sweeps": r"number of sweeps",
    "motivation": r"motivation",
}

SAMPLE_FIELDS = [
    "capillary_id",
    "sample_name",
    "pi_group",
    "user",
    "crsid",
    "composition",
    "capillary",
    "measurement",
    "consent",
    "notes",
    "scan_length_min",
    "scan_length_s",
    "transmission",
    "upper_T_K",
    "lower_T_K",
    "sweep_rate_K_min",
    "sweeps",
    "motivation",
    "source",
]

RESOLVED_FIELDS = [
    "datalab_prefix",
    "item_id",
    "create",
    "name",
    "creator_ids",
    "group_ids",
    "background",
    "upload",
    "problems",
]


def _map_header(row) -> dict[str, int] | None:
    columns: dict[str, int] = {}
    for idx, cell in enumerate(row):
        text = clean(cell).lower()
        if not text:
            continue
        for key, pattern in SAMPLE_COLUMNS.items():
            if key not in columns and re.search(pattern, text):
                columns[key] = idx
                break
    if "capillary_id" in columns and ("sample_name" in columns or "crsid" in columns):
        return columns
    return None


def read_samples_excel(
    samples_excel_path: Path, session: str | None = None, skip_sheets=("README",)
) -> list[dict]:
    """Read every sample table in the Excel workbook into a list of flat dicts.

    The sheets are free-form: each has a header row somewhere near the top
    (found by looking for a "Capillary ID" column), and PI groups are marked
    by placeholder rows like `Grey | RGXXX`. Example rows are dropped.

    """
    import openpyxl

    workbook = openpyxl.load_workbook(samples_excel_path, data_only=True, read_only=True)
    samples: dict[str, dict] = {}

    for sheet in workbook.worksheets:
        if sheet.title in skip_sheets:
            continue
        rows = list(sheet.iter_rows(values_only=True))
        header_idx, columns = None, None
        for idx, row in enumerate(rows[:30]):
            columns = _map_header(row)
            if columns:
                header_idx = idx
                break
        if header_idx is None:
            continue

        pi_group = ""
        for row_num, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):

            def get(key, row=row, columns=columns):
                idx = columns.get(key)
                return clean(row[idx]) if idx is not None and idx < len(row) else ""

            capillary_id = get("capillary_id")
            if not capillary_id:
                continue
            if m := re.match(r"^(\S+)\s*\((.*)\)$", capillary_id):
                # e.g. "VT43 (priority 1)": the ID column is meant to be fixed
                issue(
                    f"{sheet.title}!{row_num}",
                    f"Capillary ID {capillary_id!r} has a note in it; using {m.group(1)!r}",
                    "check",
                )
                capillary_id = m.group(1)
            if capillary_id.upper().endswith("XXX"):
                # Placeholder row marking the start of a PI group block
                pi_group = get("group")
                continue
            if get("group").lower() == "example":
                continue

            record = {key: get(key) for key in SAMPLE_COLUMNS if key != "group"}
            record.update(
                capillary_id=capillary_id,
                user=get("group"),
                pi_group=pi_group,
                crsid=get("crsid").lower(),
                measurement=sheet.title,
                source=f"{sheet.title}!{row_num}",
            )

            key = norm_id(capillary_id)
            if key in samples:
                previous = samples[key]
                same = all(previous.get(k) == record.get(k) for k in record if k not in ("source",))
                issue(
                    record["source"],
                    f"Capillary {capillary_id} appears twice (also {previous['source']})",
                    "check" if same else "fix",
                    "delete the duplicate row"
                    if same
                    else "give one of them a new ID; keeping the first",
                )
                continue
            samples[key] = record

        _check_session_mentions(sheet.title, rows, session)

    return list(samples.values())


def _check_session_mentions(sheet_title: str, rows, session: str | None) -> None:
    """Catch acknowledgement text copy-pasted from a previous BAG."""
    if not session:
        return
    for row_num, row in enumerate(rows, start=1):
        for cell in row:
            for mention in re.findall(r"\bCY\d+-\d+\b", clean(cell), flags=re.I):
                if mention.lower() != session.lower():
                    issue(
                        f"{sheet_title}!{row_num}",
                        f"Acknowledgement text names proposal {mention}, not {session}",
                        "check",
                        f"change to {session.upper()}",
                    )


ELEMENTS = set(
    "H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As "
    "Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu "
    "Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np "
    "Pu Am Cm Bk Cf Es Fm Md No Lr D".split()
)


def _formula_problems(chunk: str) -> tuple[list[str], list[str], list[str]]:
    """Split one formula-ish chunk into (unknown elements, abbreviations, repeated elements)."""
    unknown, abbreviations = [], []
    # Anything unparseable inside brackets is treated as a ligand abbreviation, e.g. (Pyz)
    for group in re.findall(r"\(([^()]*)\)", chunk):
        tokens = re.findall(r"([A-Z][a-z]?)|([a-z]+)", group)
        if any(
            (t and t not in ELEMENTS) or (low and low not in ("x", "y", "z")) for t, low in tokens
        ):
            abbreviations.append(group)
    chunk = re.sub(
        r"\(([^()]*)\)", lambda m: "" if m.group(1) in abbreviations else m.group(0), chunk
    )
    for symbol, lower in re.findall(r"([A-Z][a-z]?)|([a-z]+)", chunk):
        if symbol and symbol not in ELEMENTS:
            unknown.append(symbol)
        elif lower and lower not in ("x", "y", "z"):
            (unknown if len(lower) == 1 else abbreviations).append(lower)
    # e.g. LiNi0.8Ni0.1Mn0.1O2: the same element twice, each with a fractional subscript
    fractional = re.findall(r"([A-Z][a-z]?)\d*\.\d+", re.sub(r"\(.*?\)", "", chunk))
    repeated = sorted({e for e in fractional if fractional.count(e) > 1})
    return unknown, abbreviations, repeated


def check_composition(composition: str) -> list[tuple[str, str, str]]:
    """Return (severity, problem, suggestion) tuples for likely typos in a composition cell.

    Only flags things that look like mistakes in a formula (a dropped capital letter,
    the same element given twice); free text and abbreviations are ignored.

    """
    results = []
    for chunk in re.split(r"[\s+_·]+|(?<=[A-Za-z])-(?=[A-Z])", composition):
        if not chunk or not re.search(r"\d", chunk):
            # Only check things with subscripts; words such as "Ex situ" are left alone
            continue
        unknown, _, repeated = _formula_problems(chunk)
        # A lone lowercase letter is almost always a dropped capital (e.g. "Mn0.68i0.25" for Ni);
        # unknown capitalised symbols are usually abbreviations (FA, MA, Ex1...) so are ignored
        unknown = [u for u in unknown if len(u) == 1 and u.islower()]
        if unknown:
            results.append(
                (
                    "check",
                    f"'{chunk}' contains {unknown}, which is not an element",
                    "dropped capital letter, e.g. Ni?",
                )
            )
        if repeated:
            results.append(("check", f"'{chunk}' lists {', '.join(repeated)} twice", "typo?"))
    return results


def _ids(samples: list[dict]) -> str:
    ids = [s["capillary_id"] for s in samples]
    return ", ".join(ids) if len(ids) <= 4 else f"{ids[0]} … {ids[-1]} ({len(ids)} rows)"


def check_samples(samples: list[dict], positions: dict[int, str]) -> None:
    """Sanity checks on the sheet contents that the parser itself can't fix.

    Identical problems on many rows are reported once, listing the capillaries.

    """
    grouped = defaultdict(list)

    names = defaultdict(list)
    for s in samples:
        if s.get("sample_name"):
            names[s["sample_name"]].append(s)
        else:
            grouped[("fix", "No sample name", "")].append(s)
        if not s.get("crsid"):
            grouped[("fix", "No CRSID, so we can't tell whose sample this is", "")].append(s)
        for severity, problem, suggestion in check_composition(s.get("composition", "")):
            grouped[(severity, f"Composition {s['composition']!r}: {problem}", suggestion)].append(
                s
            )
        transmission = s.get("transmission", "")
        if transmission and not _is_float(transmission):
            grouped[
                (
                    "check",
                    f"Transmission column contains {transmission!r}",
                    "move it to the Notes column",
                )
            ].append(s)
        if not s.get("pi_group"):
            grouped[
                (
                    "check",
                    f"Sheet {s['measurement']} has no PI group header rows (e.g. 'Grey | RGXXX')",
                    "so the datalab can only come from `users:` in beamtime.yaml or the overrides",
                )
            ].append(s)

    for (severity, problem, suggestion), rows in grouped.items():
        sheets = sorted({r["source"].split("!")[0] for r in rows})
        issue(f"{'/'.join(sheets)}: {_ids(rows)}", problem, severity, suggestion)

    for name, dupes in names.items():
        if len(dupes) > 1:
            issue(
                ", ".join(f"{d['source']} ({d['capillary_id']})" for d in dupes),
                f"Sample name {name!r} is used for {len(dupes)} capillaries",
                "check" if len({d["measurement"] for d in dupes}) > 1 else "fix",
                "same sample measured twice (fine), or a copy/paste error?"
                if len({d["measurement"] for d in dupes}) > 1
                else "probably a copy/paste error; names should be unique",
            )

    crsids_by_user = defaultdict(set)
    for s in samples:
        if s.get("user") and s.get("crsid"):
            crsids_by_user[s["user"]].add(s["crsid"])
    for user, crsids in crsids_by_user.items():
        if len(crsids) > 1:
            issue(
                f"user {user!r}",
                f"Several CRSIDs {sorted(crsids)}",
                "fix",
                "looks drag-filled in Excel; one CRSID per person",
            )

    known = {norm_id(s["capillary_id"]) for s in samples}
    missing = defaultdict(list)
    for position, name in sorted(positions.items()):
        if norm_id(name) not in known:
            missing[re.sub(r"\d+$", "", name.strip())].append(name.strip())
    for stem, ids in missing.items():
        issue(
            "run lists (processing/*.csv)",
            f"{len(ids)} capillaries were loaded on the robot but are not in the sample sheet: "
            f"{ids[0]}" + (f" … {ids[-1]}" if len(ids) > 1 else ""),
            "fix",
            "add their rows (or overrides) so the data can be uploaded",
        )


def read_position_tables(beamtime: Beamtime) -> dict[int, str]:
    """Build a robot position -> capillary ID lookup from the run list CSVs."""
    positions: dict[int, tuple[str, str]] = {}
    for csv_path in sorted(beamtime.processing_dir.glob("*.csv")):
        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            fields = reader.fieldnames or []
            pos_col = next((c for c in fields if "position" in c.lower()), None)
            name_col = next((c for c in fields if c.strip().lower() == "sample_name"), None)
            if not pos_col or not name_col:
                continue
            for row in reader:
                try:
                    position = int(float(row[pos_col]))
                except (TypeError, ValueError):
                    continue
                name = clean(row[name_col])
                if position in positions and norm_id(positions[position][0]) != norm_id(name):
                    warn(
                        f"Robot position {position} is {positions[position][0]!r} in "
                        f"{positions[position][1]} but {name!r} in {csv_path.name}"
                    )
                    continue
                positions[position] = (name, csv_path.name)
    return {pos: name for pos, (name, _) in positions.items()}


OVERRIDE_ALIASES = {
    "capillary_id": ["capillary_id", "capillary id", "capillary id (fixed, do not change)"],
    "datalab_prefix": ["datalab_prefix", "datalab prefix", "prefix"],
    "item_id": ["item_id", "datalab id", "datalab_id"],
    "create": ["create"],
    "name": ["name"],
    "creator_ids": ["creator_ids", "datalab user", "datalab_user", "creator_id", "account"],
    "group_ids": ["group_ids", "groups", "datalab group"],
    "upload": ["upload"],
    "background": ["background"],
    "description": ["description"],
}


def load_overrides(path: Path | None) -> dict[str, dict]:
    """Load per-capillary overrides; only non-empty cells override anything.

    Accepts either the documented column names or those of the hand-edited
    datalab export sheet (e.g. "datalab prefix", "datalab id", "datalab user").

    """
    if not path:
        return {}
    if not path.exists():
        # Fatal rather than a warning: without the overrides, samples silently fall back
        # to defaults (e.g. creating new items instead of attaching to existing ones)
        raise FileNotFoundError(
            f"Overrides file {path} (from `overrides_file` in beamtime.yaml) does not exist; "
            "restore it or remove the `overrides_file` key"
        )
    overrides = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        lookup = {clean(c).lower(): c for c in reader.fieldnames or []}
        columns = {}
        for key, aliases in OVERRIDE_ALIASES.items():
            for alias in aliases:
                if alias in lookup:
                    columns[key] = lookup[alias]
                    break
        if "capillary_id" not in columns:
            raise ValueError(f"No capillary ID column found in overrides file {path}")
        for row in reader:
            capillary_id = clean(row[columns["capillary_id"]])
            if not capillary_id or clean(row.get("Group/user")).lower() == "example":
                continue
            values = {k: clean(row[c]) for k, c in columns.items() if clean(row.get(c))}
            overrides[norm_id(capillary_id)] = values
    return overrides


def choose_background(capillary: str, backgrounds: dict[str, Path]) -> str:
    text = capillary.lower()
    if "quartz" in text and "quartz" in backgrounds:
        return "quartz"
    if any(k in text for k in ("boro", "glass")) and "glass" in backgrounds:
        return "glass"
    return ""


def resolve_samples(
    samples: list[dict], users: dict, overrides: dict, beamtime: Beamtime
) -> list[dict]:
    """Apply overrides and the user lookup to decide where each sample goes."""
    by_id = {norm_id(s["capillary_id"]): dict(s) for s in samples}

    # Overrides can also introduce capillaries that are missing from the sheet
    for key, override in overrides.items():
        if key not in by_id:
            by_id[key] = {f: "" for f in SAMPLE_FIELDS}
            by_id[key].update(capillary_id=key, source="overrides")

    resolved = []
    for key, sample in by_id.items():
        override = overrides.get(key, {})
        problems = []
        user = users.get(sample.get("crsid", ""), {})
        prefix = (
            override.get("datalab_prefix")
            or user.get("datalab_prefix")
            or beamtime.group_prefixes.get(sample.get("pi_group", "").lower(), "")
        )
        creator_ids = split_ids(override.get("creator_ids", "")) or user.get("creator_ids", [])
        group_ids = split_ids(override.get("group_ids", "")) or user.get("group_ids", [])
        item_id = override.get("item_id", "")
        # yes: always create; no: must already exist; auto: reuse item_id if it exists, else create
        # yes: always create; no: must already exist; auto: look for an existing item
        # (by item_id, or by the sample name if none is given) and create one if not found
        create = {True: "yes", False: "no"}.get(truthy(override.get("create", "")), "auto")

        # Only an explicit "Yes" counts as consent; blank (or a missing column) means no
        upload = truthy(override.get("upload", ""))
        if upload is None:
            upload = truthy(sample.get("consent", "")) is True

        background = override.get("background") or choose_background(
            sample.get("capillary", ""), beamtime.backgrounds
        )

        if not prefix:
            problems.append("no datalab")
        elif prefix not in beamtime.datalabs:
            problems.append(f"unknown datalab prefix {prefix!r}")
        if not creator_ids and create == "yes":
            problems.append("no creator ids")
        elif not creator_ids and create == "auto":
            problems.append("no creator ids (ok only if the item already exists)")
        if not sample.get("crsid") and sample.get("source") != "overrides":
            problems.append("no crsid")

        sample.update(
            datalab_prefix=prefix,
            item_id=item_id,
            create=create,
            name=override.get("name") or sample.get("sample_name") or sample["capillary_id"],
            creator_ids=";".join(creator_ids),
            group_ids=";".join(group_ids),
            background=background,
            upload="yes" if upload else "no",
            problems="; ".join(problems),
        )
        if override.get("description"):
            sample["notes"] = override["description"]
        resolved.append(sample)

    _check_crsid_consistency(resolved)
    return resolved


def _check_crsid_consistency(samples: list[dict]) -> None:
    """Catch drag-fill errors in the creator IDs (e.g. 66fa..., 67fa..., 68fa...)."""
    creators_by_crsid = defaultdict(set)
    for s in samples:
        if s.get("crsid") and s.get("creator_ids"):
            creators_by_crsid[s["crsid"]].add(s["creator_ids"])
    for crsid, creators in creators_by_crsid.items():
        if len(creators) > 1:
            issue(
                f"overrides (CRSID {crsid})",
                f"{len(creators)} different datalab creator IDs: {', '.join(sorted(creators))}",
                "fix",
                "looks drag-filled; set the one correct account under `users:` in beamtime.yaml "
                "and remove it from the overrides",
            )


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_users_template(path: Path, samples: list[dict], users: dict) -> None:
    """Write a `users:` block covering every CRSID seen this beamtime, ready to paste
    into beamtime.yaml. Existing entries are kept; others are pre-filled from the
    resolved samples where unambiguous and left blank otherwise."""
    entries: dict[str, dict] = {}
    for s in samples:
        crsid = s.get("crsid")
        if not crsid:
            continue
        entry = entries.setdefault(
            crsid,
            {"name": s.get("user", ""), "datalab": set(), "account": set(), "groups": set()},
        )
        entry["name"] = entry["name"] or s.get("user", "")
        if s.get("datalab_prefix"):
            entry["datalab"].add(s["datalab_prefix"])
        if s.get("creator_ids"):
            entry["account"].add(s["creator_ids"])
        if s.get("group_ids"):
            entry["groups"].add(s["group_ids"])

    lines = [
        "# CRSID -> datalab user lookup; paste into beamtime.yaml (or a shared users file)",
        "# account: datalab person immutable_id(s); groups: datalab group ID(s) to share with",
        "users:",
    ]
    for crsid in sorted(entries):
        known = users.get(crsid, {})
        entry = entries[crsid]
        name = known.get("name") or entry["name"]

        def _one(values: set, field: str) -> tuple[str, str]:
            if len(values) == 1:
                return next(iter(values)), ""
            if len(values) > 1:
                return "", f"  # TODO: ambiguous {field}: {', '.join(sorted(values))}"
            return "", "  # TODO"

        datalab, datalab_note = (
            (known.get("datalab_prefix"), "")
            if known.get("datalab_prefix")
            else _one(entry["datalab"], "datalab")
        )
        account_values = set(
            known.get("creator_ids") and [";".join(known["creator_ids"])] or entry["account"]
        )
        account, account_note = _one(account_values, "account")
        groups = known.get("group_ids") or split_ids(";".join(entry["groups"]))

        lines.append(f"  {crsid}:" + (f"  # {name}" if name else ""))
        lines.append(f'    datalab: "{datalab}"{datalab_note}')
        accounts = split_ids(account)
        if len(accounts) > 1:
            lines.append(f"    account: [{', '.join(f'"{a}"' for a in accounts)}]{account_note}")
        else:
            lines.append(f'    account: "{account}"{account_note}')
        lines.append(f"    groups: [{', '.join(f'"{g}"' for g in groups)}]")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def load_samples(beamtime: Beamtime) -> list[dict]:
    if not beamtime.sample_excel:
        raise ValueError("No `sample_excel` given in the beamtime YAML")
    samples = read_samples_excel(beamtime.sample_excel, beamtime.session)
    check_samples(samples, read_position_tables(beamtime))
    overrides = load_overrides(beamtime.overrides_file)
    return resolve_samples(samples, beamtime.users, overrides, beamtime), beamtime.users


def cmd_samples(beamtime: Beamtime, args) -> None:
    samples, users = load_samples(beamtime)
    out = beamtime.out_dir / "samples.csv"
    write_csv(out, samples, SAMPLE_FIELDS + RESOLVED_FIELDS)
    write_users_template(beamtime.out_dir / "users.template.yaml", samples, users)
    write_issues(
        beamtime.out_dir / "spreadsheet_issues.md",
        f"Problems found in {beamtime.sample_excel.name}",
    )

    per_prefix = defaultdict(int)
    for s in samples:
        if s["upload"] == "yes" and not s["problems"]:
            per_prefix[s["datalab_prefix"]] += 1
    # Only samples that will be uploaded matter; the rest are skipped anyway
    flagged = [s for s in samples if s["problems"] and s["upload"] == "yes"]
    print(f"\nRead {len(samples)} samples from {beamtime.sample_excel.name}")
    for prefix, n in sorted(per_prefix.items()):
        ok(f"{prefix}: {n} samples ready")
    if flagged:
        print(f"\n{len(flagged)} samples need attention:")
        for s in flagged:
            warn(f"{s['capillary_id']:8s} {s['name']:20s} {s['crsid']:8s} {s['problems']}")
    print(f"\nWrote {out} and {out.parent / 'users.template.yaml'}")


# ---------------------------------------------------------------------------
# Step 2: match scans on disk to samples
# ---------------------------------------------------------------------------


def parse_rt_logs(processing_dir: Path) -> dict[str, dict]:
    """Parse `file_number, sample_id, ...` style logs written by the batch scripts."""
    entries = {}
    for log in sorted(processing_dir.glob("*.log")):
        header = None
        for line in log.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            if "sample_id" in parts:
                header = parts
                continue
            if header is None or not parts[0].isdigit():
                continue
            row = dict(zip(header, parts))
            entries[parts[0]] = {
                "sample_id": row.get("sample_id", ""),
                "position": row.get("sample_position") or row.get("position", ""),
                "scan_time_s": row.get("scan_time_seconds", ""),
                "description": row.get("description", ""),
                "spos": row.get("spos_mm", ""),
                "timestamp": row.get("time") or row.get("start_time", ""),
                "log": log.name,
            }
    return entries


def parse_temperature_logs(beamtime: Beamtime) -> dict[str, dict]:
    """Parse VT logs (`scan, T before, T after, T average, description, time`)."""
    entries = {}
    seen_hashes: dict[str, str] = {}
    for log in sorted(beamtime.processing_dir.glob("*.log")):
        text = log.read_text(errors="replace")
        rows = [
            [p.strip() for p in line.split(",")]
            for line in text.splitlines()
            if re.match(r"^\d{6,}\s*,", line)
        ]
        # Temperature logs have numeric columns 2-4; RT logs have a sample ID in column 2
        rows = [r for r in rows if len(r) >= 5 and _is_float(r[1]) and _is_float(r[3])]
        if not rows:
            continue
        digest = hashlib.md5(text.encode()).hexdigest()
        if digest in seen_hashes:
            issue(
                f"processing/{log.name}",
                f"Identical to {seen_hashes[digest]}, so its temperatures belong to another run",
                "fix",
                "find the real log for this run; temperatures are left blank for now",
            )
            continue
        seen_hashes[digest] = log.name
        unit = "C" if any(fnmatch.fnmatch(log.name, p) for p in beamtime.celsius_logs) else "K"
        for r in rows:
            entries[r[0]] = {
                "T_start": r[1],
                "T_end": r[2],
                "T_avg": r[3],
                "T_unit": unit,
                "description": r[4],
                "timestamp": r[5] if len(r) > 5 else "",
                "T_log": log.name,
            }
    return entries


def _is_float(value: str) -> bool:
    try:
        float(value)
        return True
    except ValueError:
        return False


def parse_gda_log(path: Path) -> dict[str, dict]:
    """Recover the robot position, spos and cryostream temperature for each scan."""
    entries = {}
    position = spos = temperature = None
    previous = None
    if not path.exists():
        return entries
    for line in path.read_text(errors="replace").splitlines():
        if m := re.search(r"Move completed: sample : ([-\d.]+)", line):
            position = int(float(m.group(1)))
        elif m := re.search(r"Move completed: spos : ([-\d.eE+]+)", line):
            spos = round(float(m.group(1)), 3)
        elif m := re.search(r"\bocs : (?:Temperature: )?([-\d.]+)", line):
            # Both "Move completed: ocs : Temperature: 100.12" and periodic "ocs : 105.03 Cooling"
            temperature = float(m.group(1))
        elif "Clear Sample from Diffractometer" in line:
            position = None
        elif m := re.search(r"Writing data to file: .*/(\d+)\.dat", line):
            if previous:
                previous["cryostream_end_K"] = temperature
            previous = entries[m.group(1)] = {
                "position": position,
                "spos": spos,
                "cryostream_K": temperature,
                "cryostream_end_K": None,
                "timestamp": line.split("|")[0].strip(),
            }
    return entries


def collect_scans(beamtime: Beamtime, samples: list[dict]) -> list[dict]:
    known_ids = {norm_id(s["capillary_id"]): s["capillary_id"] for s in samples}
    positions = read_position_tables(beamtime)
    rt_log = parse_rt_logs(beamtime.processing_dir)
    temperatures = parse_temperature_logs(beamtime)
    special = {
        p.resolve(): (role, name)
        for role, files in (
            ("background", beamtime.backgrounds),
            ("calibration", beamtime.calibration),
        )
        for name, p in files.items()
    }

    folders = [beamtime.root] + sorted(
        d for d in beamtime.root.iterdir() if d.is_dir() and d.name not in IGNORED_FOLDERS
    )
    scans = []
    for folder in folders:
        gda = parse_gda_log(folder / "gdaterminal.log")
        folder_name = "" if folder == beamtime.root else folder.name
        folder_match = re.match(r"^([A-Za-z]+\d+)", folder_name)
        folder_sample = known_ids.get(norm_id(folder_match.group(1))) if folder_match else None

        for xye in sorted(folder.glob(f"*{SUMMED_SUFFIX}")):
            scan = xye.name.removesuffix(SUMMED_SUFFIX)
            entry = {
                "scan": scan,
                "path": str(xye.relative_to(beamtime.root)),
                "folder": folder_name,
                "sample_id": "",
                "matched_by": "",
                "kind": "",
                "series": "",
                "condition": "",
                "T_start": "",
                "T_end": "",
                "T_avg": "",
                "T_unit": "",
                "timestamp": "",
                "spos": "",
                "scan_time_s": "",
                "position": "",
                "role": "sample",
                "notes": "",
            }

            if xye.resolve() in special:
                role, name = special[xye.resolve()]
                entry.update(role=role, sample_id=name, matched_by="beamtime.yaml")

            gda_entry = gda.get(scan, {})
            gda_id = positions.get(gda_entry.get("position")) if gda_entry else None
            if gda_id:
                gda_id = resolve_id(gda_id, known_ids)[0]
            # A VT log names its run (`VT43_300_100_500.log`), and so its sample, even
            # when the scans were written into another sample's folder.
            t_log = temperatures.get(scan, {}).get("T_log", "")
            t_log_match = re.match(r"^([A-Za-z]+\d+)", t_log)
            t_log_sample = known_ids.get(norm_id(t_log_match.group(1))) if t_log_match else None

            if scan in rt_log:
                log = rt_log[scan]
                log_id, suffix = resolve_id(log["sample_id"], known_ids)
                if suffix:
                    entry["notes"] = f"logged as {log['sample_id']}"
                entry.update(
                    sample_id=entry["sample_id"] or log_id,
                    matched_by=entry["matched_by"] or f"log:{log['log']}",
                    kind="rt",
                    condition=log["description"],
                    timestamp=log["timestamp"],
                    spos=log["spos"],
                    scan_time_s=log["scan_time_s"],
                    position=log["position"],
                )
                if gda_id and norm_id(gda_id) != norm_id(log_id):
                    entry["notes"] = f"GDA robot position suggests {gda_id}"
                    issue(
                        f"scan {scan}",
                        f"{log['log']} says {log_id} but the GDA robot position says {gda_id}",
                        "check",
                    )
            elif t_log_sample and not entry["sample_id"]:
                entry.update(sample_id=t_log_sample, matched_by=f"vt-log:{t_log}")
                if gda_id:  # robot position known: take timing from GDA, as for other scans
                    entry.update(
                        timestamp=gda_entry["timestamp"],
                        spos=gda_entry["spos"],
                        position=gda_entry["position"],
                    )
                if gda_id and norm_id(gda_id) != norm_id(t_log_sample):
                    entry["notes"] = f"GDA robot position suggests {gda_id}"
            elif gda_id:
                entry.update(
                    sample_id=gda_id,
                    matched_by=f"gda-position:{gda_entry['position']}",
                    timestamp=gda_entry["timestamp"],
                    spos=gda_entry["spos"],
                    position=gda_entry["position"],
                )
            elif folder_sample:
                entry.update(sample_id=folder_sample, matched_by=f"folder:{folder_name}")

            if scan in temperatures:
                t = temperatures[scan]
                entry.update(
                    kind="vt",
                    # Name the series after its folder, unless the log says the run
                    # belongs to another sample than the folder does.
                    series=(
                        Path(t_log).stem
                        if t_log_sample and folder_sample != t_log_sample
                        else folder_name or Path(t_log).stem
                    ),
                    T_start=t["T_start"],
                    T_end=t["T_end"],
                    T_avg=t["T_avg"],
                    T_unit=t["T_unit"],
                    timestamp=entry["timestamp"] or t["timestamp"],
                    condition=f"{t['description']}; T = {t['T_avg']} {t['T_unit']} (avg)",
                )
            elif (
                (folder_sample or folder_name)
                and not entry["kind"]  # a run list already says what this scan was
                and gda_entry.get("cryostream_K")
                and gda_entry.get("cryostream_end_K")
                and abs(gda_entry["cryostream_end_K"] - gda_entry["cryostream_K"]) > 0.5
            ):
                # Ramping cryostream with no (usable) VT log: rebuild temperatures from GDA readbacks
                t0, t1 = gda_entry["cryostream_K"], gda_entry["cryostream_end_K"]
                entry.update(
                    kind="vt",
                    series=folder_name,
                    T_start=f"{t0:.2f}",
                    T_end=f"{t1:.2f}",
                    T_avg=f"{(t0 + t1) / 2:.2f}",
                    T_unit="K",
                    condition=f"T ≈ {(t0 + t1) / 2:.1f} K (from GDA cryostream readback)",
                    notes="temperature from gdaterminal.log",
                )
            elif folder_sample and not entry["kind"] and entry["sample_id"] == folder_sample:
                entry.update(
                    kind="vt", series=folder_name, condition="VT series (no temperature log)"
                )
            elif folder_sample and not entry["kind"]:
                # Another sample's scan written into this VT folder: not part of its series
                entry["condition"] = f"Scan written to {folder_name}/; temperature not recorded"
            elif gda_entry.get("cryostream_K") and not entry["kind"]:
                t_k = gda_entry["cryostream_K"]
                entry.update(
                    kind="fixed_T",
                    T_avg=f"{t_k:.1f}",
                    T_unit="K",
                    condition=f"Cryostream at {t_k:.1f} K",
                )
            if not entry["kind"]:
                entry["kind"] = entry["role"] if entry["role"] != "sample" else "unknown"
            if not entry["timestamp"]:
                entry["timestamp"] = gda_entry.get("timestamp", "")
            if beamtime.scan_time_s:
                # The batch scripts' descriptions keep whatever scan time they were
                # written with; `beam.scan_time_s` in the yaml records the real one.
                seconds = f"{beamtime.scan_time_s:g}"
                entry["scan_time_s"] = seconds
                entry["condition"] = re.sub(
                    r"\b\d+(?:\.\d+)? ?(?:second|sec|s)\b", f"{seconds} second", entry["condition"]
                )
            scans.append(entry)
    return scans


SCAN_FIELDS = [
    "scan",
    "sample_id",
    "role",
    "kind",
    "series",
    "condition",
    "T_start",
    "T_end",
    "T_avg",
    "T_unit",
    "timestamp",
    "spos",
    "scan_time_s",
    "position",
    "matched_by",
    "path",
    "folder",
    "notes",
]


def cmd_scans(beamtime: Beamtime, args) -> None:
    samples, _ = load_samples(beamtime)
    ISSUES.clear()  # sheet problems are reported by the `samples` step
    scans = collect_scans(beamtime, samples)
    out = beamtime.out_dir / "scans.csv"
    write_csv(out, scans, SCAN_FIELDS)

    by_id = {norm_id(s["capillary_id"]): s for s in samples}
    unmatched = [s for s in scans if not s["sample_id"]]
    unknown = defaultdict(list)
    for s in scans:
        if s["sample_id"] and s["role"] == "sample" and norm_id(s["sample_id"]) not in by_id:
            unknown[s["sample_id"]].append(s["scan"])
    vt_no_temp = defaultdict(int)
    for s in scans:
        if s["kind"] == "vt" and not s["T_avg"]:
            vt_no_temp[s["series"]] += 1

    kinds = defaultdict(int)
    for s in scans:
        kinds[s["kind"]] += 1
    print(f"\nFound {len(scans)} summed scans: " + ", ".join(f"{k}={v}" for k, v in kinds.items()))
    if unmatched:
        issue(
            "scans",
            f"{len(unmatched)} scans could not be matched to any sample: "
            + ", ".join(s["scan"] for s in unmatched),
            "fix",
        )
    unknown_by_stem = defaultdict(list)
    for sample_id, scan_numbers in sorted(unknown.items(), key=lambda kv: kv[1][0]):
        unknown_by_stem[re.sub(r"\d+$", "", sample_id)].append((sample_id, scan_numbers))
    for members in unknown_by_stem.values():
        all_scans = sorted(n for _, ns in members for n in ns)
        ids = [m[0] for m in members]
        issue(
            f"scans {all_scans[0]}" + (f"–{all_scans[-1]}" if len(all_scans) > 1 else ""),
            f"{', '.join(ids) if len(ids) <= 3 else f'{ids[0]} … {ids[-1]} ({len(ids)} capillaries)'} "
            f"measured ({len(all_scans)} scans) but not in the sample sheet",
            "fix",
            "add to the sheet or the overrides file",
        )
    gda_temps = defaultdict(int)
    for s in scans:
        if s["notes"] == "temperature from gdaterminal.log":
            gda_temps[s["series"]] += 1
    for series, n in gda_temps.items():
        issue(
            f"VT series {series}",
            f"No usable temperature log; {n} scan temperatures rebuilt from GDA cryostream readback",
            "info",
        )
    for series, n in vt_no_temp.items():
        issue(f"VT series {series}", f"{n} scans have no temperature (log missing or wrong)", "fix")
    never_measured = [
        s["capillary_id"]
        for s in samples
        if s["upload"] == "yes"
        and not any(norm_id(x["sample_id"]) == norm_id(s["capillary_id"]) for x in scans)
    ]
    if never_measured:
        issue(
            "samples",
            f"Consent given but no scans found: {', '.join(never_measured)}",
            "info",
            "not measured, or measured under a different ID?",
        )
    check_calibration(beamtime)
    print(f"\nWrote {out}")
    write_issues(
        beamtime.out_dir / "scan_issues.md", f"Problems matching scans for {beamtime.session}"
    )


# ---------------------------------------------------------------------------
# Calibration (Si standard) helpers
# ---------------------------------------------------------------------------


def find_calibration_inp(beamtime: Beamtime) -> Path | None:
    for path in beamtime.calibration.values():
        candidates = sorted(path.parent.glob("*.inp"))
        if candidates:
            return candidates[0]
    return None


def read_si_calibration(inp_path: Path) -> dict[str, float]:
    """Pull the refined instrument parameters out of the Si TOPAS input."""
    params = {}
    for line in inp_path.read_text(errors="replace").splitlines():
        line = line.split("'")[0]
        if m := re.match(r"^\s*prm\s+!?(\w+)\s+([-+\d.eE]+)", line):
            # e.g. `pku_I11_15keV` -> `pku`
            params[m.group(1).split("_")[0]] = float(m.group(2))
        elif m := re.match(r"^\s*(Rp|Rs)\s+([-+\d.eE]+)", line):
            params[m.group(1)] = float(m.group(2))
    return params


def check_calibration(beamtime: Beamtime) -> dict[str, float]:
    inp = find_calibration_inp(beamtime)
    if not inp:
        warn("No Si calibration .inp found next to the calibration pattern")
        return {}
    params = read_si_calibration(inp)
    if "wavelength" in params and abs(params["wavelength"] - beamtime.wavelength) > 1e-4:
        issue(
            "beamtime.yaml",
            f"Wavelength {beamtime.wavelength} Å differs from the Si refinement in "
            f"{inp.name} ({params['wavelength']:.6f} Å)",
            "check",
            "decide which value to publish with the data",
        )
    if "zero" in params and abs(params["zero"] - beamtime.zero_error) > 0.01:
        issue(
            "beamtime.yaml",
            f"Zero error {beamtime.zero_error_str}° differs from the Si refinement in "
            f"{inp.name} ({params['zero']:.5f}°)",
            "check",
            "possibly a factor-of-10 typo",
        )
    return params


# ---------------------------------------------------------------------------
# Step 3: the index (an ELN-format RO-Crate with datalab sidecars)
#
# `<beamtime>/ro-crate-metadata.json` lists one item per sample (capillary),
# plus the calibration item; nothing else. Each item is a folder
# `<beamtime>/datalab/<item_id>/` holding a `metadata.json` sidecar in datalab's
# own item model (as in datalab's .eln exports): the item, its files and one XRD
# block per RT/fixed-temperature scan or VT series. The crate also lists each
# item's raw files (.nxs, .dat, .hdf5, ISPyB snapshots), which are archived but
# never uploaded.
#
# Each scan's reduced NeXus file (`processed/<scan>_reduced_mythen3.nxs`, the
# summed pattern plus the detector frames and the scan's metadata: monitors,
# ring current, count time, times) is one of the item's files, so it is uploaded
# alongside the patterns but not used by any block. Turn this off with
# `index: {include_nexus: false}`.
#
# The index holds no personal data and doesn't depend on consent: samples are
# named by their capillary ID only. Sample names, owners and consent come from
# the sheet and beamtime.yaml at upload time, which is driven by the sidecars.
#
# In a sidecar, files are referenced by their path in the beamtime folder (both
# in `files[].location` and in each block's `file_ids`), as they have no server
# IDs until uploaded.
# ---------------------------------------------------------------------------

INDEX_DIR = "datalab"
IGNORED_FOLDERS.add(INDEX_DIR)


def _iso(timestamp: str) -> str:
    """`2026-09-09 13:02:19,390` -> `2026-09-09T13:02:19.390` (other text unchanged)."""
    if re.match(r"^\d{4}-\d{2}-\d{2} \d", timestamp or ""):
        return timestamp.replace(" ", "T", 1).replace(",", ".")
    return timestamp


def _software_version() -> str | None:
    try:
        return subprocess.run(
            ["git", "describe", "--always", "--dirty"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


NEXUS_SUFFIX = "_reduced_mythen3.nxs"


def nexus_for_scan(xye: Path, scan: str) -> Path | None:
    """The reduced NeXus file a summed pattern was written alongside, if present."""
    path = xye.parent / "processed" / f"{scan}{NEXUS_SUFFIX}"
    return path if path.is_file() else None


def nexus_files(beamtime: Beamtime, specs: list[dict]) -> list[Path]:
    """The reduced NeXus files for the scans in these block specs (if enabled)."""
    if not beamtime.index.get("include_nexus", True):
        return []
    out = []
    for spec in specs:
        for xye in spec["files"]:
            scan = Path(xye).name.removesuffix(SUMMED_SUFFIX)
            if (nexus := nexus_for_scan(Path(xye), scan)) is not None:
                out.append(nexus)
    return list(dict.fromkeys(out))


def raw_files_for_scan(beamtime: Beamtime, xye: Path, scan: str) -> list[Path]:
    """The raw files a summed pattern was made from, plus the ISPyB capillary snapshots."""
    candidates = [
        xye.parent / f"{scan}.nxs",
        xye.parent / f"{scan}.dat",
        xye.parent / f"mythen3_{scan}.hdf5",
        beamtime.root / f"mythen3_{scan}.hdf5",
    ]
    snapshots = beamtime.root / ".ispyb" / f"{scan}_mythen_nx"
    if snapshots.is_dir():
        # xtal_snapshot1t.jpg etc. are thumbnails of the same image
        candidates += [p for p in sorted(snapshots.glob("*.jpg")) if not p.stem.endswith("t")]
    seen, out = set(), []
    for p in candidates:
        if p.is_file() and p.resolve() not in seen:
            seen.add(p.resolve())
            out.append(p)
    return out


def _block_id(tag: str) -> str:
    """A stable block ID for the sidecar, e.g. "scan 1474917" -> "scan-1474917"."""
    return re.sub(r"[^A-Za-z0-9]+", "-", tag.strip("[]")).strip("-").lower()


def item_sidecar(
    beamtime: Beamtime, item_id: str, name: str, description: str, specs: list[dict], extra_files
) -> dict:
    """A datalab item (as in datalab's .eln `metadata.json`) for these block specs."""

    def location(path: Path) -> str:
        return path.resolve().relative_to(beamtime.root.resolve()).as_posix()

    files, blocks = [], {}
    for spec in specs:
        block_id = _block_id(spec["tag"])
        if block_id in blocks:
            raise ValueError(f"Two blocks with ID {block_id!r} on {item_id}")
        blocks[block_id] = {
            "block_id": block_id,
            "blocktype": "xrd",
            "item_id": item_id,
            **spec["data"],
            "file_ids": [location(p) for p in spec["files"]],
            "metadata": spec.get("metadata", {}),
        }
        files += spec["files"]
    files += list(extra_files)
    return {
        "type": "samples",
        "item_id": item_id,
        "name": name,
        "date": beamtime.date,
        "description": description,
        "collections": [{"collection_id": beamtime.collection_id}],
        "files": [{"name": p.name, "location": location(p)} for p in files],
        "blocks_obj": blocks,
        "display_order": list(blocks),
    }


def add_funding(crate, funding: list[dict]) -> None:
    """Record funding on the root dataset, from `index.funding` in beamtime.yaml:

        index:
          funding:
            - funder: "Engineering and Physical Sciences Research Council"
              funder_id: "https://ror.org/0439y7842"   # ROR, if known
              grant: "EP/X000000/1"                    # grant number, if any
              name: "Grant title"                      # optional

    Funders become `funder` Organizations and grants `funding` Grants (schema.org).
    """
    funders, grants = {}, []
    for i, entry in enumerate(funding, 1):
        name = (entry.get("funder") or "").strip()
        if not name:
            warn(f"beamtime.yaml: index.funding entry {i} has no funder; skipped")
            continue
        funder_id = entry.get("funder_id") or f"#funder-{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')}"
        if funder_id not in funders:
            funders[funder_id] = crate.add_entity({"@id": funder_id, "@type": "Organization", "name": name})
        if entry.get("grant"):
            grant = str(entry["grant"]).strip()
            grants.append(
                crate.add_entity(
                    {
                        "@id": f"#grant-{re.sub(r'[^A-Za-z0-9]+', '-', grant).strip('-')}",
                        "@type": "Grant",
                        "identifier": grant,
                        "funder": funders[funder_id],
                        **({"name": entry["name"]} if entry.get("name") else {}),
                    }
                )
            )
    if funders:
        crate.set_root(funder=list(funders.values()))
    if grants:
        crate.set_root(funding=grants)
    if not funding:
        warn("beamtime.yaml: no index.funding -> the crate won't say who funded this work")


def build_index(beamtime: Beamtime, samples: list[dict], scans: list[dict], checksums=False):
    """Write the sidecars and return the `eln_crate.Crate` (call `.write()` to save it)."""
    from eln_crate import Crate

    cfg = beamtime.index
    publisher = cfg.get("publisher") or {}
    crate = Crate(
        beamtime.root,
        name=f"Diamond Light Source i11 BAG {beamtime.session}",
        publisher={
            "@id": publisher.get("id") or publisher.get("url") or "#publisher",
            "name": publisher.get("name") or f"i11 BAG {beamtime.session} users",
            **({"url": publisher["url"]} if publisher.get("url") else {}),
        },
        software={
            "@id": "#dls-i11-tools",
            "name": "dls-i11-tools scripts/ingest_beamtime.py",
            **({"version": v} if (v := _software_version()) else {}),
        },
        checksums=checksums,
        identifier=beamtime.session,
        description=(
            f"Powder X-ray diffraction measured on beamline i11 at Diamond Light Source "
            f"during BAG visit {beamtime.session}: one item per sample (capillary ID), plus "
            "the Si calibration and empty capillaries. Each item's metadata.json is a "
            f"datalab item. {beamtime.acknowledgement}"
        ),
        **({"dateCreated": beamtime.date} if beamtime.date else {}),
    )
    add_funding(crate, cfg.get("funding") or [])
    index_dir = beamtime.root / INDEX_DIR
    written = set()

    cal_id = calibration_item_id(beamtime)
    cal_specs = calibration_specs(beamtime)
    if cal_specs:
        crate.add_item(
            index_dir / cal_id,
            item_sidecar(
                beamtime,
                cal_id,
                f"{beamtime.session} Si calibration and empty capillaries",
                calibration_description(beamtime),
                cal_specs,
                [*calibration_extra_files(beamtime), *nexus_files(beamtime, cal_specs)],
            ),
            [
                *{p: None for s in cal_specs for p in s["files"]},
                *calibration_extra_files(beamtime),
                *nexus_files(beamtime, cal_specs),
            ],
            name=cal_id,
            identifier=cal_id,
        )
        written.add(cal_id)

    # The sheet is only used for the capillary type and requested VT programme
    # (for the block comments), never for names or people, so samples measured
    # but missing from the sheet are indexed all the same
    sheet = {norm_id(s["capillary_id"]): s for s in samples}
    scans_by_sample = defaultdict(list)
    for s in scans:
        if s["role"] == "sample" and s["sample_id"]:
            scans_by_sample[norm_id(s["sample_id"])].append(s)
    for key, sample_scans in sorted(scans_by_sample.items()):
        capillary_id = sheet.get(key, {}).get("capillary_id") or sample_scans[0]["sample_id"]
        sample = {
            "capillary_id": capillary_id,
            **{
                k: sheet.get(key, {}).get(k, "")
                for k in ("capillary", "lower_T_K", "upper_T_K", "sweep_rate_K_min", "sweeps")
            },
        }
        item_id = f"{beamtime.session}-{capillary_id}"
        folder = index_dir / item_id
        specs = sample_specs(beamtime, sample, sample_scans)
        extra = []
        for spec in specs:
            if spec["metadata"]["kind"] == "vt":
                log_path = folder / f"{capillary_id}_{spec['metadata']['series']}.csv"
                write_csv(log_path, spec["scans"], SCAN_FIELDS)
                extra.append(log_path)
        extra += nexus_files(beamtime, specs)
        raw = [
            p
            for spec in specs
            for s in spec["scans"]
            for p in raw_files_for_scan(beamtime, beamtime.root / s["path"], s["scan"])
        ]
        timestamps = sorted(_iso(s["timestamp"]) for s in sample_scans if s["timestamp"])
        crate.add_item(
            folder,
            item_sidecar(
                beamtime,
                item_id,
                capillary_id,
                f"Capillary {capillary_id} measured at Diamond i11 BAG {beamtime.session}.",
                specs,
                extra,
            ),
            [*(p for spec in specs for p in spec["files"]), *extra, *raw],
            name=capillary_id,
            identifier=capillary_id,
            **({"dateCreated": timestamps[0]} if timestamps else {}),
        )
        written.add(item_id)

    # Remove the sidecars of items that are no longer in the index (only ever
    # files this step writes: metadata.json and the VT temperature CSVs)
    if index_dir.is_dir():
        for folder in index_dir.iterdir():
            if folder.name in written or not folder.is_dir():
                continue
            ours = [p for p in folder.iterdir() if p.name == "metadata.json" or p.suffix == ".csv"]
            if ours and len(ours) == len(list(folder.iterdir())):
                for p in ours:
                    p.unlink()
                folder.rmdir()
                warn(f"Removed stale index item {folder.relative_to(beamtime.root)}")
    return crate


def load_index(beamtime: Beamtime) -> dict[str, dict]:
    """The sidecars in the index, keyed by normalised capillary ID (or calibration item ID)."""
    from eln_crate import read_items

    if not beamtime.index_file.exists():
        raise SystemExit(f"No index at {beamtime.index_file}: run the `index` step first")
    items = {}
    for node, _, sidecar in read_items(beamtime.index_file):
        if not sidecar:
            raise SystemExit(f"{node['@id']} has no metadata.json: re-run the `index` step")
        items[norm_id(node["identifier"])] = sidecar

    # Warn if the folder has changed since the index was written
    on_disk = {
        str(p.relative_to(beamtime.root))
        for folder in [beamtime.root]
        + [d for d in beamtime.root.iterdir() if d.is_dir() and d.name not in IGNORED_FOLDERS]
        for p in folder.glob(f"*{SUMMED_SUFFIX}")
    }
    indexed = {f["location"] for s in items.values() for f in s["files"]}
    if new := {p for p in on_disk - indexed if not any(
        p == str(c.relative_to(beamtime.root)) for c in beamtime.backgrounds.values()
    )}:
        warn(f"{len(new)} scans on disk are not in the index (unmatched, or re-run `index`)")
    if gone := {p for p in indexed if not (beamtime.root / p).exists()}:
        warn(f"{len(gone)} files in the index are no longer on disk: re-run `index`")
    return items


def sidecar_specs(beamtime: Beamtime, sidecar: dict, vt_stride: int = 1) -> tuple[list, list]:
    """The block specs and item-level files (those in no block) to upload for a sidecar."""
    specs, in_blocks = [], set()
    for block_id in sidecar["display_order"]:
        block = sidecar["blocks_obj"][block_id]
        files = [beamtime.root / loc for loc in block["file_ids"]]
        in_blocks.update(block["file_ids"])
        if block.get("metadata", {}).get("kind") == "vt" and vt_stride > 1:
            kept = files[::vt_stride]
            files = kept if files[-1] in kept else [*kept, files[-1]]
        tag = re.search(r"\[[^\]]+\]", block["title"])
        specs.append(
            {
                "tag": tag.group(0) if tag else block["title"],
                "files": files,
                "data": {
                    k: block[k] for k in ("wavelength", "title", "freeform_comment") if k in block
                },
                "metadata": block.get("metadata", {}),
            }
        )
    extra = [beamtime.root / f["location"] for f in sidecar["files"] if f["location"] not in in_blocks]
    # With a VT stride, skip the NeXus files of the scans that aren't uploaded either
    uploaded = {Path(p).name.removesuffix(SUMMED_SUFFIX) for s in specs for p in s["files"]}
    extra = [
        p
        for p in extra
        if not p.name.endswith(NEXUS_SUFFIX) or p.name.removesuffix(NEXUS_SUFFIX) in uploaded
    ]
    return specs, extra


def sidecar_scans(sidecar: dict) -> list[dict]:
    """The scans in a sidecar's blocks (scan number, path, kind and condition)."""
    scans = []
    for block_id in sidecar["display_order"]:
        block = sidecar["blocks_obj"][block_id]
        meta = block.get("metadata", {})
        for loc in block["file_ids"]:
            scans.append(
                {
                    "scan": Path(loc).name.removesuffix(SUMMED_SUFFIX),
                    "path": loc,
                    "kind": meta.get("kind", ""),
                    "condition": meta.get("condition", ""),
                }
            )
    return scans


def cmd_index(beamtime: Beamtime, args) -> None:
    samples, _ = load_samples(beamtime)
    ISSUES.clear()  # problems are reported by the `samples` and `scans` steps
    scans = collect_scans(beamtime, samples)
    crate = build_index(beamtime, samples, scans, checksums=args.checksums)
    out = crate.write()
    n_items = len(crate.entities["./"]["hasPart"])
    n_files = sum(1 for n in crate.entities.values() if n["@type"] == "File")
    unmatched = sum(1 for s in scans if s["role"] == "sample" and not s["sample_id"])
    ok(f"Wrote {out} and {n_items} sidecars under {beamtime.root / INDEX_DIR}/ ({n_files} files)")
    if unmatched:
        warn(f"{unmatched} scans matched no sample and are not indexed (see the `scans` step)")


# ---------------------------------------------------------------------------
# Step 4: upload to datalab
# ---------------------------------------------------------------------------


def build_upload_plan(
    samples: list[dict], index: dict[str, dict], only_prefix=None, only=None
) -> dict[str, list[dict]]:
    """Which indexed samples go to which datalab: those with consent and a destination.

    `index` is from `load_index`; each plan entry holds the sample (from the sheet)
    and its sidecar.

    """
    plan = defaultdict(list)
    for sample in samples:
        key = norm_id(sample["capillary_id"])
        if only and key not in {norm_id(o) for o in only}:
            continue
        if only_prefix and sample["datalab_prefix"] != only_prefix:
            continue
        if sample["upload"] != "yes" or key not in index:
            continue
        blocking = [
            p
            for p in sample["problems"].split("; ")
            if p.startswith(("no datalab", "unknown")) or p == "no creator ids"
        ]
        if blocking:
            warn(f"Skipping {sample['capillary_id']}: {', '.join(blocking)}")
            continue
        plan[sample["datalab_prefix"]].append({"sample": sample, "sidecar": index[key]})
    return plan


def scan_groups(scans: list[dict], vt_stride: int = 1) -> list[dict]:
    """Group scans into blocks: one per RT/fixed-T scan, one per VT series.

    Each group's `tag` is stable between runs and goes in the block title, which is
    how the block is recognised in datalab next time.

    """
    groups = []
    series = defaultdict(list)
    for s in scans:
        if s["kind"] == "vt":
            series[s["series"]].append(s)
        else:
            groups.append(
                {"title": s["condition"] or "PSD scan", "scans": [s], "tag": f"scan {s['scan']}"}
            )
    for name, members in series.items():
        members = sorted(members, key=lambda s: s["scan"])
        kept = members[::vt_stride]
        if members[-1] not in kept:
            kept.append(members[-1])
        temps = [float(s["T_avg"]) for s in members if s["T_avg"]]
        unit = members[0]["T_unit"] or "K"
        trange = f" {temps[0]:.0f}→{temps[-1]:.0f} {unit}" if temps else ""
        groups.append(
            {
                "title": f"{len(members)} scans{trange}",
                "scans": kept,
                "tag": f"VT series {name}",
                "series": name,
            }
        )
    return groups


def block_comment(beamtime: Beamtime, sample: dict, group: dict, calibration_ref: str) -> str:
    first, last = group["scans"][0], group["scans"][-1]
    scan_range = first["scan"] if first is last else f"{first['scan']}–{last['scan']}"
    lines = [
        f"Diamond Light Source i11 BAG ({beamtime.session})",
        # Timestamps from the index are ISO 8601; shown with a space as they always were
        f"Mythen3 PSD, scan {scan_range} ({first['timestamp'].replace('T', ' ', 1)})",
        f"Capillary {sample['capillary_id']}: {sample.get('capillary', '')}",
        group["title"],
        f"Wavelength: {beamtime.wavelength:.6f} Å",
        f"Zero error: {beamtime.zero_error_str}°",
        f"Calibration and empty capillaries: {calibration_ref}",
        "",
        beamtime.acknowledgement,
    ]
    if any(s["T_unit"] for s in group["scans"]) and group["scans"][0]["kind"] == "vt":
        lines.insert(4, "Per-scan temperatures are in the attached temperature log.")
    elif group["scans"][0]["kind"] == "vt" and (programme := requested_programme(sample)):
        lines.insert(4, f"No temperature log was recorded. Requested in the sample sheet: {programme}")
    return "<br>".join(lines)


def requested_programme(sample: dict) -> str:
    """The VT programme a sample's sheet row asked for, e.g. `300–573 K, 12 K/min, RT --> HT`."""
    lower, upper = sample.get("lower_T_K", ""), sample.get("upper_T_K", "")
    rate, sweeps = sample.get("sweep_rate_K_min", ""), sample.get("sweeps", "")
    parts = []
    if lower or upper:
        parts.append(f"{lower or '?'}–{upper or '?'} K")
    if rate:
        parts.append(f"{rate} K/min" if _is_float(rate) else rate)
    if sweeps:
        parts.append(sweeps)
    return ", ".join(parts)


def _block_file_ids(block: dict) -> list[str]:
    """The files a (multi-file) XRD block shows: the web UI only reads `file_ids`."""
    return list(block.get("file_ids") or [])


def _creators(ids) -> list[dict]:
    return [{"immutable_id": i} for i in ids]


def _file_ids_by_name(item: dict | None) -> dict[str, str]:
    ids = {}
    for f in (item or {}).get("files") or []:
        file_id = f.get("immutable_id") or f.get("_id")
        if isinstance(file_id, dict):
            file_id = file_id.get("$oid")
        if f.get("name") and file_id:
            ids.setdefault(f["name"], str(file_id))
    return ids


def _item_blocks(item: dict | None) -> list[dict]:
    if not item:
        return []
    blocks = item.get("blocks_obj") or {}
    return [blocks[b] for b in item.get("display_order", []) if b in blocks]


# ---------------------------------------------------------------------------
# Syncing items: datalab itself is the record of what has been uploaded. Each
# block has a tag (e.g. "[scan 1474917]") in its title; a run uploads any files
# the item doesn't have yet, creates blocks that aren't there, and corrects
# blocks whose files are wrong, so re-running is always safe.
# ---------------------------------------------------------------------------


def plan_blocks(item: dict | None, specs: list[dict]) -> list[tuple[dict, str, dict | None]]:
    """For each wanted block: ("ok" | "fix" | "create", the matching existing block)."""
    names_by_id = {v: k for k, v in _file_ids_by_name(item).items()}
    blocks = [b for b in _item_blocks(item) if b.get("blocktype", "xrd") == "xrd"]
    used: set[str] = set()
    plan = []
    for spec in specs:
        block = next(
            (
                b
                for b in blocks
                if b["block_id"] not in used and spec["tag"] in (b.get("title") or "")
            ),
            None,
        )
        if block is None:
            plan.append((spec, "create", None))
            continue
        used.add(block["block_id"])
        attached = sorted(names_by_id.get(i, i) for i in _block_file_ids(block))
        wanted = sorted(path.name for path in spec["files"])
        plan.append((spec, "ok" if attached == wanted else "fix", block))
    return plan


def summarise_plan(item: dict | None, specs: list[dict], extra_files=()) -> str:
    plan = plan_blocks(item, specs)
    counts = {a: sum(1 for _, action, _ in plan if action == a) for a in ("create", "fix")}
    have = _file_ids_by_name(item)
    wanted = {p.name for spec in specs for p in [*spec["files"], *spec.get("extra_files", [])]}
    wanted |= {p.name for p in extra_files}
    n_files = len(wanted - set(have))
    if not (counts["create"] or counts["fix"] or n_files):
        return "up to date"
    parts = []
    if counts["create"]:
        parts.append(f"{counts['create']} block(s) to add")
    if counts["fix"]:
        parts.append(f"{counts['fix']} block(s) to fix")
    if n_files:
        parts.append(f"{n_files} file(s) to upload")
    return ", ".join(parts)


def _upload_once(client, item_id: str, path: Path, files: dict[str, str]) -> str:
    if path.name not in files:
        files[path.name] = client.upload_file(item_id, path)["file_id"]
    return files[path.name]


def _set_block(client, item_id: str, block_id: str, file_ids: list[str], data: dict) -> None:
    """Set a block's file(s), wavelength, title etc. in a single update.

    The server rebuilds a block from *only* the fields sent in each update, so
    everything has to go together. Files always go in `file_ids` (even if there is
    only one): XRD is a multi-file block, and the web UI ignores the legacy `file_id`.

    """
    updated = client.update_data_block(item_id, block_id, "xrd", {**data, "file_ids": file_ids})
    # Synchronous updates return the stored block, so check the files actually stuck
    if isinstance(updated, dict) and updated.get("block_id"):
        stored = _block_file_ids(updated)
        if set(stored) != set(file_ids):
            raise RuntimeError(
                f"Block {block_id} on {item_id} has files {stored}, expected {file_ids}"
            )


def sync_item(client, item_id: str, specs: list[dict], extra_files=()) -> None:
    """Bring an item's files and XRD blocks in line with `specs`."""
    item = client.get_item(item_id=item_id)
    files = _file_ids_by_name(item)
    for spec, action, block in plan_blocks(item, specs):
        for path in spec.get("extra_files", []):
            _upload_once(client, item_id, path, files)
        if action == "ok":
            continue
        file_ids = [_upload_once(client, item_id, path, files) for path in spec["files"]]
        if action == "create":
            block_id = client.create_data_block(item_id, "xrd")["block_id"]
        else:
            block_id = block["block_id"]
        _set_block(client, item_id, block_id, file_ids, spec["data"])
        verb = "Added" if action == "create" else "Fixed"
        ok(f"  {verb} block {spec['data']['title']} ({', '.join(p.name for p in spec['files'])})")
    for path in extra_files:
        _upload_once(client, item_id, path, files)


def ensure_collection(client, beamtime: Beamtime, creator_ids: set[str]) -> None:
    try:
        client.get_collection(beamtime.collection_id)
        ok(f"Collection {beamtime.collection_id} exists")
    except Exception as exc:
        if not _is_not_found(exc):
            raise
        client.create_collection(
            beamtime.collection_id,
            {
                "title": f"Diamond i11 BAG {beamtime.session} ({beamtime.date})",
                "description": beamtime.acknowledgement,
                "additional_creators": _creators(sorted(creator_ids)),
            },
        )
        ok(f"Created collection {beamtime.collection_id}")


def calibration_item_id(beamtime: Beamtime) -> str:
    return f"{beamtime.session}_calibration"


def calibration_specs(beamtime: Beamtime) -> list[dict]:
    """Blocks for the Si standard(s) and the empty capillaries."""
    files = [("calibration", name, path) for name, path in beamtime.calibration.items()]
    files += [("background", name, path) for name, path in beamtime.backgrounds.items()]
    specs = []
    for role, name, path in files:
        title = f"Si standard ({name})" if role == "calibration" else f"Empty {name} capillary"
        specs.append(
            {
                "tag": title,
                "files": [path],
                "data": {"wavelength": beamtime.wavelength, "title": title},
            }
        )
    return specs


def calibration_extra_files(beamtime: Beamtime) -> list[Path]:
    inp = find_calibration_inp(beamtime)
    return [inp] if inp else []


def get_item_or_none(client, item_id: str) -> dict | None:
    try:
        return client.get_item(item_id=item_id)
    except Exception as exc:
        if _is_not_found(exc):
            return None
        raise


def calibration_description(beamtime: Beamtime) -> str:
    si = check_calibration(beamtime)
    description = (
        f"Instrument calibration for Diamond i11 BAG {beamtime.session}.<br>"
        f"Wavelength used for all patterns: {beamtime.wavelength:.6f} Å, "
        f"zero error {beamtime.zero_error_str}°.<br>"
    )
    if si:
        description += (
            "Si refinement (see attached .inp): "
            + ", ".join(f"{k} = {v:g}" for k, v in si.items())
            + "<br>"
        )
    return description + (
        "Empty capillaries: "
        + ", ".join(f"{k} ({p.name})" for k, p in beamtime.backgrounds.items())
        + "<br>"
        + beamtime.acknowledgement
    )


def sync_calibration(client, beamtime: Beamtime, sidecar: dict, creator_ids, group_ids=()) -> str:
    """One item per datalab holding the Si standard and empty capillary patterns."""
    item_id = sidecar["item_id"]
    if get_item_or_none(client, item_id) is None:
        client.create_item(
            item_id=item_id,
            item_data={
                "name": sidecar["name"],
                "description": sidecar["description"],
                "date": sidecar["date"],
                "creators": _creators(sorted(creator_ids)),
            },
            collection_ids=[beamtime.collection_id],
            group_ids=sorted(group_ids) or None,
        )
        ok(f"Created calibration item {item_id}")
    sync_item(client, item_id, *sidecar_specs(beamtime, sidecar))
    return item_id


# Valid datalab item IDs (pydatalab.models.utils.IDENTIFIER_REGEX), optionally with a
# refcode prefix such as "grey:"
DATALAB_ID_REGEX = re.compile(
    r"^(?:[a-z]{2,10}:)?(?:[a-zA-Z0-9]+|[a-zA-Z0-9][a-zA-Z0-9._-]+[a-zA-Z0-9])$"
)


def _is_not_found(exc: Exception) -> bool:
    return "HTTP 404" in str(exc)


def target_item_id(beamtime: Beamtime, sample: dict) -> str:
    """The item ID a new item is created with: the `datalab id` override if given,
    else the beamtime-scoped "<session>-<capillary ID>" (e.g. cy41066-5-RS3).

    The server is never left to generate an ID, so a re-run can always find the
    items an earlier run created.

    """
    return sample["item_id"] or f"{beamtime.session}-{sample['capillary_id']}"


def lookup_identifiers(beamtime: Beamtime, sample: dict) -> list[tuple[str, str]]:
    """(identifier, description) pairs to look an existing item up by, in order."""
    target = target_item_id(beamtime, sample)
    identifiers = [(target, "override" if sample["item_id"] else "beamtime ID")]
    # Without an override, also try the sample name: users' own items are often
    # named by their item ID or refcode (e.g. LF01, PLZVDQ). Names such as
    # "PBA charged 60%" can't be IDs, so they are never sent as one.
    name = sample["name"]
    if not sample["item_id"] and name != target and DATALAB_ID_REGEX.match(name):
        identifiers.append((name, "sample name"))
    return identifiers


def find_existing_item(
    client, beamtime: Beamtime, sample: dict, match_by_name: bool = False
) -> dict | None:
    """Look for an existing datalab item for this sample.

    Tries each of `lookup_identifiers` (the override or beamtime ID, then the
    sample name), first as an item ID and then as a refcode (with or without its
    prefix, e.g. PLZVDQ / cliffe:PLZVDQ). With `match_by_name`, an exact match
    on the item name is also accepted, as long as it is unique. The returned item
    has a `_matched_by` key saying how it was found.

    Returns None only if the item definitely isn't there (or isn't visible to
    this API key); any other error is raised, so that a flaky lookup never
    leads to a duplicate being created.

    """
    target = target_item_id(beamtime, sample)
    if not DATALAB_ID_REGEX.match(target):
        raise RuntimeError(f"`datalab id` {target!r} is not a valid datalab item ID")
    for identifier, how in lookup_identifiers(beamtime, sample):
        for lookup in ("item_id", "refcode"):
            try:
                item = client.get_item(**{lookup: identifier})
            except Exception as exc:
                if not _is_not_found(exc):
                    raise
                continue
            item["_matched_by"] = f"{how} {identifier!r} as {lookup.replace('_', ' ')}"
            return item
    if match_by_name and sample["name"]:
        matches = [
            item
            for item in client.search_items(sample["name"], item_types="samples")
            if item.get("name", "").strip() == sample["name"].strip()
        ]
        if len(matches) > 1:
            raise RuntimeError(
                f"{len(matches)} items are named {sample['name']!r} "
                f"({', '.join(m.get('refcode') or m['item_id'] for m in matches)}); "
                "set `datalab id` in the overrides to pick one"
            )
        if matches:
            return {**matches[0], "_matched_by": f"exact name {sample['name']!r}"}
    return None


def sample_specs(beamtime: Beamtime, sample: dict, scans: list[dict]) -> list[dict]:
    """One block per RT/fixed-temperature scan and one per VT series (all its scans)."""
    calibration_ref = calibration_item_id(beamtime)
    specs = []
    for group in scan_groups(scans):
        tag = group["tag"]
        first = group["scans"][0]
        specs.append(
            {
                "tag": f"[{tag}]",
                "files": [beamtime.root / s["path"] for s in group["scans"]],
                "scans": group["scans"],
                "data": {
                    "wavelength": beamtime.wavelength,
                    "title": f"Powder XRD: Diamond i11 {beamtime.session} [{tag}] {group['title']}",
                    "freeform_comment": block_comment(beamtime, sample, group, calibration_ref),
                },
                "metadata": (
                    {"kind": "vt", "series": group["series"], "scans": len(group["scans"])}
                    if first["kind"] == "vt"
                    else {"kind": first["kind"], "condition": first["condition"]}
                ),
            }
        )
    return specs


def resolve_existing(client, beamtime: Beamtime, entries, match_by_name) -> None:
    """Fill in `existing` (the full item, or None) or `lookup_error` on each plan entry."""
    for entry in entries:
        sample = entry["sample"]
        entry["existing"], entry["lookup_error"] = None, None
        if sample["create"] == "yes":
            continue
        try:
            found = find_existing_item(client, beamtime, sample, match_by_name)
            if found and "blocks_obj" not in found:
                # Search results are summaries; fetch the whole item to see its blocks
                found = {
                    **client.get_item(item_id=found["item_id"]),
                    "_matched_by": found["_matched_by"],
                }
            entry["existing"] = found
        except Exception as exc:
            entry["lookup_error"] = str(exc).splitlines()[0][:150]
        if not entry["existing"] and sample["create"] == "no":
            entry["lookup_error"] = entry["lookup_error"] or (
                f"no item with item ID or refcode {target_item_id(beamtime, sample)!r} "
                "(and create=no)"
            )


def describe_target(entry: dict) -> str:
    sample = entry["sample"]
    if entry.get("lookup_error"):
        return f"{RED}LOOKUP FAILED{RESET}: {entry['lookup_error']}"
    if entry.get("existing"):
        existing = entry["existing"]
        todo = summarise_plan(existing, entry["specs"], entry["extra"])
        how = existing.get("_matched_by", "")
        flag = (
            f" {YELLOW}[found by {how}]{RESET}"
            if how and not how.startswith(("beamtime ID", "override"))
            else ""
        )
        return f"existing {existing['item_id']} ({existing.get('refcode')}): {todo}{flag}"
    if "existing" not in entry:
        # Offline: we don't know what's in datalab
        return f"{entry['target_id']} (if it exists, else new)"
    if not split_ids(sample["creator_ids"]):
        return f"{RED}new, but no creator IDs{RESET}"
    return f"new {entry['target_id']}: {len(entry['specs'])} block(s)"


def sync_sample(client, beamtime: Beamtime, entry: dict) -> None:
    sample = entry["sample"]
    if entry.get("lookup_error"):
        raise RuntimeError(f"not uploading, lookup failed: {entry['lookup_error']}")
    existing = entry.get("existing")
    if existing:
        item_id = existing["item_id"]
        if summarise_plan(existing, entry["specs"], entry["extra"]) == "up to date":
            return
        ok(f"{sample['capillary_id']}: updating existing {item_id} ({existing.get('refcode')})")
    else:
        if not split_ids(sample["creator_ids"]):
            raise RuntimeError(
                f"{entry['target_id']} does not exist and there are no "
                "creator IDs to create it with (only the uploader would see it)"
            )
        item = client.create_item(
            item_id=entry["target_id"],
            item_data={
                "name": sample["name"],
                "date": beamtime.date,
                "description": (
                    f"Capillary {sample['capillary_id']} ({sample.get('capillary', '')}) "
                    f"measured at Diamond i11 BAG {beamtime.session}."
                    + (f"<br>{sample['notes']}" if sample.get("notes") else "")
                ),
                "creators": _creators(split_ids(sample["creator_ids"])),
            },
            collection_ids=[beamtime.collection_id],
            group_ids=split_ids(sample.get("group_ids", "")) or None,
        )
        item_id = item["item_id"]
        ok(f"{sample['capillary_id']}: created {item_id} ({item.get('refcode')})")
    sync_item(client, item_id, entry["specs"], entry["extra"])


def print_plan(prefix: str, url: str, entries: list[dict], calibration: str | None) -> None:
    n_blocks = sum(len(e["specs"]) for e in entries)
    print(f"\n{prefix} ({url}): {len(entries)} samples, {n_blocks} XRD blocks wanted")
    if calibration is not None:
        print(f"  calibration item: {calibration}")
    for e in entries:
        s = e["sample"]
        print(f"  {s['capillary_id']:8s} {s['name']:22s} -> {describe_target(e)}")
    if "existing" in (entries[0] if entries else {}):
        existing = sum(1 for e in entries if e.get("existing"))
        failed = sum(1 for e in entries if e.get("lookup_error"))
        print(
            f"  => {existing} existing, {len(entries) - existing - failed} new, "
            f"{failed} failed lookups"
        )


def cmd_upload(beamtime: Beamtime, args) -> None:
    samples, _ = load_samples(beamtime)
    index = load_index(beamtime)
    check_calibration(beamtime)
    calibration_sidecar = index.get(norm_id(calibration_item_id(beamtime)))
    if calibration_sidecar is None:
        raise SystemExit("The index has no calibration item: check `beam:` in beamtime.yaml")
    plan = build_upload_plan(samples, index, args.only_prefix, args.only)
    for entries in plan.values():
        for e in entries:
            e["specs"], e["extra"] = sidecar_specs(beamtime, e["sidecar"], args.vt_stride)
            e["target_id"] = target_item_id(beamtime, e["sample"])

    mode = "EXECUTING" if args.execute else "dry run"
    if args.offline:
        mode += ", offline: not checking datalab for existing items"
    if args.elevate_permissions:
        mode += ", elevated permissions"
    print(f"\n{'=' * 60}\nUPLOAD PLAN ({mode})")

    if args.offline:
        if args.execute:
            raise SystemExit("--offline cannot be combined with --execute")
        for prefix, entries in plan.items():
            print_plan(prefix, beamtime.datalabs[prefix], entries, None)
        return

    from datalab_api import DatalabClient

    for prefix, entries in plan.items():
        url = beamtime.datalabs[prefix]
        try:
            with DatalabClient(url, elevate_permissions=args.elevate_permissions) as client:
                user = client.authenticate() or {}
                print(
                    f"\n{prefix}: authenticated to {client.datalab_api_url} as "
                    f"{user.get('display_name', '?')} ({user.get('role', '?')})"
                )
                if args.elevate_permissions and user.get("role") != "admin":
                    warn(
                        f"--elevate-permissions has no effect on {prefix}: this API key's account "
                        "is not an admin, so other people's items will not be visible"
                    )
                resolve_existing(client, beamtime, entries, args.match_by_name)
                calibration = get_item_or_none(client, calibration_item_id(beamtime))
                print_plan(
                    prefix,
                    url,
                    entries,
                    summarise_plan(calibration, *sidecar_specs(beamtime, calibration_sidecar))
                    if calibration
                    else "new",
                )
                if not args.execute:
                    continue

                print(f"\n{GREEN}Uploading {len(entries)} samples to {prefix} ({url}){RESET}")
                creator_ids = {i for e in entries for i in split_ids(e["sample"]["creator_ids"])}
                group_ids = {
                    g for e in entries for g in split_ids(e["sample"].get("group_ids", ""))
                }
                ensure_collection(client, beamtime, creator_ids)
                sync_calibration(client, beamtime, calibration_sidecar, creator_ids, group_ids)
                for entry in entries:
                    try:
                        sync_sample(client, beamtime, entry)
                    except Exception as exc:
                        error(f"Failed {entry['sample']['capillary_id']}: {exc}")
        except Exception as exc:
            error(f"Could not {'upload to' if args.execute else 'check'} {prefix}: {exc}")
    print("=" * 60)
    if not args.execute:
        print("\nDry run only; re-run with --execute to upload.")


# ---------------------------------------------------------------------------
# Step 4: TOPAS inputs for a first-pass background refinement
# ---------------------------------------------------------------------------

TOPAS_TEMPLATE = """\
'Generated by dls-i11-tools/scripts/ingest_beamtime.py for {session}
'Sample {capillary_id} ({name}), scan {scan}: {condition}
'First pass: refines only a Chebyshev background plus a scaled empty
'{background} capillary, then writes the background-subtracted pattern.
'Add your phases at the bottom for a proper Rietveld/Pawley refinement.

iters 10000
chi2_convergence_criteria 0.0001
do_errors

'i11 instrumental parameters from the Si calibration ({si_file}): do not refine
Rp {Rp}
Rs {Rs}
prm !pku_I11 {pku}
prm !pkv_I11 {pkv}
prm !pkw_I11 {pkw}
prm !pkz_I11 {pkz}
prm !pky_I11 {pky}
prm !pkx_I11 {pkx}
prm !axial_I11 {axial}
'Wavelength and zero error from {lambda_source} (they are strongly correlated, keep them paired)
prm !wavelength_I11 {wavelength}
prm !zero_I11 {zero}

xdd "{data}" xye_format
	start_X {start_X}
	finish_X {finish_X}
	x_calculation_step = 0.001; convolution_step 4

	'Asymmetric weighting: points above the calculated pattern (i.e. Bragg peaks)
	'are strongly down-weighted so the background follows the baseline.
	'Delete these two lines once you have added phases.
	weighting = If(Yobs > Ycalc, {peak_weight}, 1) / Max(Yobs, 1);
	recal_weighting_on_iter

	bkg @ {bkg_terms}

	'Empty capillary measured during this BAG, with a refined scale
	user_y empty_capillary "{background_file}"
	prm cap_scale 1 min 0
	fit_obj = cap_scale * empty_capillary;

	lam ymin_on_ymax 0.0001 la 1.0 lo =wavelength_I11; lh 0.0005
	LP_Factor(!lpf, 90)
	Zero_Error(!zero_err, =zero_I11;)
	Simple_Axial_Model(!axial_mdl, =axial_I11;)

	xdd_out "{stem}_bkgsub.xye" load out_record out_fmt out_eqn
	{{
		" %11.5f" = X;
		" %15.5f" = Yobs - Ycalc;
		" %15.5f\\n" = SigmaYobs;
	}}

	'Add phases here, including the instrumental peak shape in each, e.g.
	'str
	'	TCHZ_Peak_Type(pku,=pku_I11;, pkv,=pkv_I11;, pkw,=pkw_I11;, pkz,=pkz_I11;, pky,=pky_I11;, pkx,=pkx_I11;)
"""


def insitu_zips(beamtime: Beamtime, only: list[str] | None = None) -> list[Path]:
    """Write one zip per VT series in the layout of datalab's `insitu-xrd` block.

    Each zip holds one folder (as the block expects) with `xrd/` (the series' summed patterns) and `log/temperature.csv`
    (`scan_number,Temp,start_time,end_time`, one row per pattern in scan order). The
    block assumes °C and pairs temperatures with patterns by row, so temperatures are
    converted to °C and scans without a temperature are left out of the zip. The
    times let the block plot against time: the VT log's timestamp is the end of the
    scan, and it started `scan_time_s` earlier.

    """
    import zipfile

    out_dir = beamtime.out_dir / "insitu"
    written = []
    wanted = {norm_id(i) for i in only or []}
    for key, sidecar in load_index(beamtime).items():
        if wanted and key not in wanted:
            continue
        locations = {f["name"]: f["location"] for f in sidecar.get("files", [])}
        for block_id in sidecar.get("display_order", []):
            block = sidecar["blocks_obj"][block_id]
            meta = block.get("metadata") or {}
            if meta.get("kind") != "vt":
                continue
            series = meta["series"]
            log_name = next((n for n in locations if n.endswith(f"_{series}.csv")), None)
            if not log_name:
                warn(f"{sidecar['item_id']} {series}: no temperature log, so no in situ zip")
                continue
            with open(beamtime.root / locations[log_name]) as f:
                temperatures = {
                    r["scan"]: (float(r["T_avg"]), r["T_unit"], r.get("timestamp"), r.get("scan_time_s"))
                    for r in csv.DictReader(f)
                    if r.get("T_avg")
                }
            rows, members = [], []
            for location in block["file_ids"]:
                scan = Path(location).name.removesuffix(SUMMED_SUFFIX)
                if scan not in temperatures:
                    continue
                value, unit, end, duration = temperatures[scan]
                start = ""
                if end and duration:
                    end_dt = dt.datetime.fromisoformat(end)
                    start = (end_dt - dt.timedelta(seconds=float(duration))).isoformat(sep=" ")
                    end = end_dt.isoformat(sep=" ")
                rows.append((scan, value - 273.15 if unit == "K" else value, start, end or ""))
                members.append(location)
            if not rows:
                warn(f"{sidecar['item_id']} {series}: no scans with a temperature")
                continue
            skipped = len(block["file_ids"]) - len(rows)
            if skipped:
                warn(f"{sidecar['item_id']} {series}: {skipped} scans have no temperature; left out")
            out = out_dir / f"{sidecar['item_id']}_{series}.zip"
            out.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for location in members:
                    z.write(beamtime.root / location, f"{out.stem}/xrd/{Path(location).name}")
                log = "scan_number,Temp,start_time,end_time\n" + "".join(
                    f"{s},{v:.2f},{start},{end}\n" for s, v, start, end in rows
                )
                z.writestr(f"{out.stem}/log/temperature.csv", log)
            written.append(out)
            print(f"  {out.name}: {len(rows)} scans, {min(r[1] for r in rows):.1f} to "
                  f"{max(r[1] for r in rows):.1f} °C")
    return written


def cmd_insitu(beamtime: Beamtime, args) -> None:
    written = insitu_zips(beamtime, args.only)
    if written:
        ok(f"Wrote {len(written)} in situ zips to {written[0].parent}")
        print(
            "Upload one to an item and add an 'XRD insitu' block: mode 'log', XRD folder 'xrd', "
            "time series folder 'log'"
        )


def cmd_topas(beamtime: Beamtime, args) -> None:
    si_inp = find_calibration_inp(beamtime)
    if not si_inp:
        error("Need the Si calibration .inp to write TOPAS inputs")
        return
    si = check_calibration(beamtime)
    missing = {"pku", "pkv", "pkw", "pkz", "pky", "pkx", "axial", "wavelength", "zero"} - set(si)
    if missing:
        error(f"Si calibration is missing parameters: {sorted(missing)}")
        return

    samples, _ = load_samples(beamtime)
    plan = build_upload_plan(samples, load_index(beamtime), args.only_prefix, args.only)
    cfg = beamtime.topas
    if cfg.get("use_si_refined_wavelength", True):
        lambda_zero = {
            "wavelength": si["wavelength"],
            "zero": si["zero"],
            "lambda_source": f"the Si refinement ({si_inp.name})",
        }
    else:
        lambda_zero = {
            "wavelength": beamtime.wavelength,
            "zero": beamtime.zero_error,
            "lambda_source": "beamtime.yaml",
        }
    written = []
    for prefix, entries in plan.items():
        for entry in entries:
            sample = entry["sample"]
            background = sample["background"]
            if background not in beamtime.backgrounds:
                warn(
                    f"No empty capillary for {sample['capillary_id']} ({sample.get('capillary')}), skipping"
                )
                continue
            for s in sidecar_scans(entry["sidecar"]):
                if s["kind"] == "vt" and not args.include_vt:
                    continue
                folder = beamtime.out_dir / "topas" / prefix / sample["capillary_id"]
                folder.mkdir(parents=True, exist_ok=True)
                inp = folder / f"{s['scan']}.inp"
                inp.write_text(
                    TOPAS_TEMPLATE.format(
                        session=beamtime.session,
                        capillary_id=sample["capillary_id"],
                        name=sample["name"],
                        scan=s["scan"],
                        condition=s["condition"],
                        background=background,
                        si_file=si_inp.name,
                        data=(beamtime.root / s["path"]).resolve(),
                        background_file=beamtime.backgrounds[background].resolve(),
                        stem=s["scan"],
                        start_X=cfg.get("start_X", 2),
                        finish_X=cfg.get("finish_X", 90),
                        peak_weight=cfg.get("peak_weight", 0.01),
                        bkg_terms=" ".join(["0"] * int(cfg.get("chebyshev_terms", 6))),
                        Rp=si.get("Rp", 4800),
                        Rs=si.get("Rs", 720),
                        **{k: si[k] for k in ("pku", "pkv", "pkw", "pkz", "pky", "pkx", "axial")},
                        **lambda_zero,
                    )
                )
                written.append(inp)
    ok(f"Wrote {len(written)} TOPAS inputs under {beamtime.out_dir / 'topas'}")

    if not args.run:
        return
    command = cfg.get("command")
    if not command:
        error("Set `topas.command` in beamtime.yaml (e.g. 'wine /path/to/tc.exe') to run TOPAS")
        return
    failures = 0
    for inp in written:
        result = subprocess.run(
            [*shlex.split(command), inp.name],
            cwd=inp.parent,
            capture_output=True,
            text=True,
            check=False,
        )
        (inp.with_suffix(".log")).write_text(result.stdout + result.stderr)
        if result.returncode != 0 or not inp.with_name(f"{inp.stem}_bkgsub.xye").exists():
            failures += 1
            error(f"TOPAS failed for {inp} (see {inp.with_suffix('.log').name})")
    ok(f"Ran TOPAS on {len(written) - failures}/{len(written)} inputs")


# ---------------------------------------------------------------------------


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Ingest i11 beamtime data into datalab.",
        epilog=(
            "Each step has its own options, e.g. `%(prog)s beamtime.yaml upload --help`. "
            "To upload to a single datalab: "
            "`%(prog)s beamtime.yaml upload --only-prefix fihm [--execute]`."
        ),
    )
    parser.add_argument("beamtime_yaml_path", type=Path, help="Path to the beamtime YAML file")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("samples", help="Parse the Excel sheet into samples.csv")
    sub.add_parser("scans", help="Match scans on disk to samples, writing scans.csv")
    index = sub.add_parser(
        "index",
        help="Write ro-crate-metadata.json and datalab/<item>/metadata.json sidecars into the beamtime folder; "
        "upload and topas read the scans from it",
    )
    index.add_argument(
        "--checksums", action="store_true", help="Record the sha256 of every file (slow)"
    )

    def _filters(p):
        p.add_argument("--only-prefix", help="Only process this datalab prefix")
        p.add_argument("--only", nargs="+", help="Only process these capillary IDs")

    upload = sub.add_parser("upload", help="Upload to datalab (dry run without --execute)")
    _filters(upload)
    upload.add_argument("--execute", action="store_true", help="Actually upload")
    upload.add_argument(
        "--offline",
        action="store_true",
        help="Dry run without contacting datalab (so existing items can't be detected)",
    )
    upload.add_argument(
        "--match-by-name",
        action="store_true",
        help=(
            "Also treat an item with exactly the same name as the sample as existing, "
            "if it is the only one (otherwise only item IDs and refcodes are matched)"
        ),
    )
    upload.add_argument(
        "--elevate-permissions",
        action="store_true",
        help=(
            "Use datalab's admin super-user mode, so existing items belonging to other users "
            "can be found and attached to (requires an admin API key)"
        ),
    )
    upload.add_argument(
        "--vt-stride", type=int, default=1, help="Only upload every Nth scan of VT series"
    )

    insitu = sub.add_parser(
        "insitu", help="Write one zip per VT series for datalab's 'XRD insitu' block"
    )
    insitu.add_argument("--only", nargs="+", help="Only these capillary IDs")

    topas = sub.add_parser("topas", help="Write (and optionally run) TOPAS inputs")
    _filters(topas)
    topas.add_argument("--run", action="store_true", help="Run TOPAS with `topas.command`")
    topas.add_argument("--include-vt", action="store_true", help="Also write inputs for VT scans")

    args = parser.parse_args()
    beamtime = read_beamtime_yaml(args.beamtime_yaml_path)
    {
        "samples": cmd_samples,
        "scans": cmd_scans,
        "index": cmd_index,
        "insitu": cmd_insitu,
        "upload": cmd_upload,
        "topas": cmd_topas,
    }[args.command](beamtime, args)


if __name__ == "__main__":
    main()
