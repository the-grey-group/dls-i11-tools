# dls-i11-tools

This repository contains some scripts for automating diffraction on the i11 beamline at Diamond Light Source.
i11 is targeted at high-angular resolution and time-resolved diffraction, with additional capability for variable temperature (VT) experiments across a temperature range of 80 - 1000 K (using cryostream and a hot air blower).

Example scripts can be found in the `examples/` folder:

1. `batch_example.py` is a real script used at i11 to automatically run a batch of room temp. PSD measurements, followed by some variable temperature runs on specific samples. 
It loads the sample ID/positions from a csv file and writes a log file that links the corresponding measurement files to the sample IDs.
2. `advanced_example.py` is a prototype script using the utility classes in this repository to provide easier control, logging and monitoring of the beamline. 
This script has NOT been field tested (as of May 2022), but may form the basis of more advanced experiments in the future.

## Ingesting a beamtime into datalab

`scripts/ingest_beamtime.py` takes a beamtime folder (as copied from `/dls/i11/data/<year>/<visit>`), the sample Excel sheet and a `beamtime.yaml`, and uploads each sample's data to the right [datalab](https://github.com/datalab-org/datalab) instance.
Install the dependencies with `pip install -r requirements.txt`; the datalab API key(s) are read from the environment as usual for [datalab-api](https://github.com/datalab-org/datalab-api).

Run the steps in order, checking the outputs in `<beamtime>/datalab_ingest/` as you go:

```shell
python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml samples   # -> samples.csv, users.template.yaml, spreadsheet_issues.md
python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml scans     # -> scans.csv, scan_issues.md
python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml upload --only-prefix grey            # dry run
python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml upload --only-prefix grey --execute  # actually upload
python scripts/ingest_beamtime.py cy41066-5/beamtime.yaml topas [--run]
```

1. **samples** reads every sheet with a "Capillary ID" header, using the `Grey | RGXXX`-style rows to set the PI group.
   It then works out the datalab and the creators for each capillary. Each value comes from the first of these that sets it:
   - the overrides CSV (keyed by capillary ID, with columns such as `datalab_prefix`, `item_id`, `create` (yes/no/blank = reuse if it exists), `name`, `creator_ids`, `group_ids`, `upload`, `background`; the hand-edited "datalab export" sheet also works as-is);
   - the `users:` block of `beamtime.yaml`, keyed by CRSID, giving each person's `datalab`, their datalab `account` (person `immutable_id`, or a list of them, all added as creators) and optionally datalab `groups` to share their items with.
     The `samples` step writes `users.template.yaml` covering every CRSID in the sheet, pre-filled where the overrides make it unambiguous, ready to paste in;
   - the `pi_groups` listed under each datalab in `datalabs:` in the YAML.

   The script never sets the chemical formula, and never changes the metadata of items that already exist in datalab (it only adds files and XRD blocks to them).
   Samples are only uploaded if their "Consent for DataLab Handling" is Yes; a blank cell (or no consent column, as on the VT sheet) means no. Override with `upload=yes`.
   Problems with the sheet (missing CRSIDs, drag-filled CRSIDs or creator IDs, implausible formulae, duplicate names, capillaries on the robot that are not in the sheet, ...) are written to `spreadsheet_issues.md`.
2. **scans** matches every `*_summed_mythen3.xye` to a capillary using the RT scan logs, then GDA robot positions (via the run list CSVs in `processing/`), then folder names (VT series), and attaches temperatures from the VT logs or cryostream readback.
3. **upload** creates one beamtime collection per datalab (shared with everyone uploaded to it, and their groups), a `<session>_calibration` item with the Si standard, its TOPAS input and the empty capillaries, then one XRD block per RT/fixed-temperature scan and one multi-file block per VT series (`--vt-stride N` to thin these).
   New items are always created with the beamtime-scoped ID `<session>-<capillary ID>` (e.g. `cy41066-5-RS3`), or the `datalab id` from the overrides if given; the server is never left to pick a random ID.
   To find existing items, the script tries that ID and then (without an override) the sample name, each as an item ID and then as a refcode (e.g. `LF01`, `PLZVDQ`); `--match-by-name` also accepts a unique exact name match.
   Matches on the sample name are flagged in the dry run so they can be checked. A failed lookup (anything other than "not found") skips the sample rather than risk a duplicate.
   The dry run does these lookups too (read-only), so its plan shows what will really happen; `--offline` skips them.
   Without admin rights, the script can only see items your API key's account can see, so existing items belonging to other users won't be found (and may be created again).
   With an admin API key, pass `--elevate-permissions` to use datalab's super-user mode so that everyone's items can be found and attached to.
   Nothing is recorded locally: datalab itself is the record of what has been uploaded.
   Every block's title carries a tag such as `[scan 1474917]` or `[VT series VT1_up]`; each run uploads only the files an item doesn't already have, adds blocks whose tag isn't there, and corrects blocks with the wrong files, so re-running is always safe, including after deleting things in datalab.
   (Renaming a block in datalab so that its tag is lost means it will be added again.)
4. **topas** writes a background-only first-pass TOPAS input per scan, using the Si peak-shape/wavelength/zero and the matching empty capillary, which writes a background-subtracted `<scan>_bkgsub.xye`.
   Set `topas.command` to run them in batch.
   These inputs have not yet been tested against a TOPAS install.

Example `beamtime.yaml`:

```yaml
session: "cy41066-5"
sample_excel: "I-11 Samples Cambridge BAG September 2026.xlsx"
date: "2026-09-15"
datalabs:
  "grey":
    url: "datalab.odbx.science"
    pi_groups: ["Grey", "Menkin"]  # Excel PI group rows ("Grey | RGXXX") that default here
  "fihm": "datalab.fihm.co.uk"     # just a URL is fine too
beam:
  zero_error: "-0.01433(4)"
  wavelength_angstrom: 0.828820
  backgrounds: {"glass": "1475326_summed_mythen3.xye", "quartz": "1475327_summed_mythen3.xye"}
  calibration: {"silicon": "Si 15 keV/1474730_summed_mythen3.xye"}  # a TOPAS .inp next to it is picked up too
overrides_file: "overrides.csv"
users:
  fs491:
    datalab: "grey"
    account: "641c5fea85f9085a40e69c40"
    groups: ["grey-group"]
  zy405: {datalab: "camsunlab", account: ["6a3d4a4530b6b10097c5e625", "65cf906326e83bd3e9b891f8"]}
temperature_logs_celsius: ["*-VT-up.log"]  # hot air blower logs are labelled K but are in °C
topas: {command: null, start_X: 2, finish_X: 90, chebyshev_terms: 6, use_si_refined_wavelength: true}
```

## Extra info

i11 has two types of detectors:

- PSD (position-sensitive detectors) for fast scans with good resolution (~ seconds per scan) (referred to as `delta` and `smythen` in GDA scripts).
- MAC (multi-analyzer crystal) for slower scans with high resolution (~ 20 minutes per scan) (referred to as `ttx` in GDA scripts).

i11 uses [GDA](http://www.opengda.org/OpenGDA/Documentation.html) server to control all apparatus.
GDA can be scripted with [Jython](https://www.jython.org/) (a Java implementation of Python 2.7) and uses [beamline-specific extensions](https://alfred.diamond.ac.uk/documentation/manuals/GDA_User_Guide/master/writing_scripts.html) (implemented as keywords, e.g., `pos <scannable> <position>`) to position samples, detectors, etc.

## Contributors

If you are interested in these scripts then drop us a line!

- Matthew Evans
- Joshua Bocarsly
