# This file was edited with the assistance of an AI model and requires human review from the contributor.
"""Build and read `ro-crate-metadata.json` indexes following the ELN file format.

This module knows nothing about any particular beamline. It describes a folder
of data in place (an "attached" RO-Crate whose root is the data folder), in the
shape of the ELN file format (https://github.com/TheELNConsortium/TheELNFileFormat)
as datalab itself exports it:

- a metadata descriptor (`ro-crate-metadata.json`) with an `sdPublisher`
  `Organization`;
- a root `Dataset` (`./`) whose `hasPart` lists one `Dataset` per item
  (e.g. per sample), and nothing else;
- each item `Dataset` is a real folder holding a `metadata.json` sidecar (the
  item's own metadata, in whatever vocabulary the producer uses: here, datalab's
  item model), and its `hasPart` lists that sidecar and the item's data files,
  which may live anywhere in the crate;
- `File`s have `name`, `encodingFormat`, `contentSize` (bytes, as a string)
  and optionally `sha256`.

Everything else about an item belongs in its sidecar, not in the crate.

"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote, unquote

CONTEXT = "https://w3id.org/ro/crate/1.1/context"
RO_CRATE_SPEC = "https://w3id.org/ro/crate/1.1"
METADATA_FILE = "ro-crate-metadata.json"
SIDECAR = "metadata.json"

ENCODING_FORMATS = {
    ".xye": "text/plain",
    ".xy": "text/plain",
    ".dat": "text/plain",
    ".log": "text/plain",
    ".inp": "text/plain",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".json": "application/json",
    ".nxs": "application/x-hdf5",
    ".hdf5": "application/x-hdf5",
    ".h5": "application/x-hdf5",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


def file_id(relative_path: str | Path, folder: bool = False) -> str:
    """The `@id` of a file (or folder) inside the crate: URI-encoded and `./`-prefixed."""
    path = quote(Path(relative_path).as_posix())
    return f"./{path}/" if folder else f"./{path}"


def id_to_path(entity_id: str) -> str:
    """Inverse of `file_id`: the relative path a data entity's `@id` points at."""
    return unquote(entity_id.removeprefix("./")).rstrip("/")


def ref(entity_id: str) -> dict:
    return {"@id": entity_id}


def sha256(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, data) -> None:
    """Write JSON atomically, so a crash never leaves a half-written index behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


class Crate:
    """An ELN-style RO-Crate describing the folder `root` in place."""

    def __init__(
        self,
        root: Path,
        *,
        name: str,
        publisher: dict,
        software: dict | None = None,
        checksums: bool = False,
        **root_properties,
    ):
        """
        Parameters:
            root: the folder the crate describes; every `@id` is relative to it.
            name: the root dataset's name.
            publisher: the `sdPublisher` Organization (`{"@id": ..., "name": ...}`).
            software: the `SoftwareApplication` that made the crate, recorded with a
                `CreateAction` as datalab does.
            checksums: record the sha256 of every file (slow for raw data).
            root_properties: other properties of the root dataset (`identifier`,
                `description`, `dateCreated`, ...).

        """
        self.root = Path(root)
        self.checksums = checksums
        self.created = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        self.entities: dict[str, dict] = {}
        publisher = {"@type": "Organization", **publisher}
        if "url" not in publisher and publisher["@id"].startswith("http"):
            publisher["url"] = publisher["@id"]
        self._add(
            {
                "@id": METADATA_FILE,
                "@type": "CreativeWork",
                "about": ref("./"),
                "conformsTo": ref(RO_CRATE_SPEC),
                "dateCreated": self.created,
                "sdPublisher": ref(publisher["@id"]),
            }
        )
        self._add({"@id": "./", "@type": "Dataset", "name": name, **root_properties, "hasPart": []})
        self._add(publisher)
        if software:
            self._add({"@type": "SoftwareApplication", **software})
            self._add(
                {
                    "@id": "#ro-crate-created",
                    "@type": "CreateAction",
                    "object": ref("./"),
                    "endTime": self.created,
                    "instrument": ref(software["@id"]),
                    "actionStatus": ref("http://schema.org/CompletedActionStatus"),
                }
            )

    def add_entity(self, node: dict) -> dict:
        """Add a contextual entity (e.g. a funder or grant) and return a reference to it."""
        self._add(node)
        return ref(node["@id"])

    def set_root(self, **properties) -> None:
        """Set properties of the root dataset."""
        self.entities["./"].update(properties)

    def _add(self, node: dict) -> None:
        if node["@id"] in self.entities:
            raise ValueError(f"Two entities with @id {node['@id']!r}")
        self.entities[node["@id"]] = node

    def add_item(
        self, folder: Path, sidecar: dict, files: list[Path], name: str, **properties
    ) -> str:
        """Add one item: write `folder/metadata.json` and list it with `files`.

        `folder` must be inside the crate root; `files` may be anywhere in it
        (a file can belong to only one item). Returns the item's `@id`.

        """
        write_json(folder / SIDECAR, sidecar)
        relative = folder.resolve().relative_to(self.root.resolve())
        item_id = file_id(relative, folder=True)
        parts = [self._file(folder / SIDECAR, description="Item metadata (datalab item model)")]
        parts += [self._file(p) for p in files]
        self._add({"@id": item_id, "@type": "Dataset", "name": name, **properties, "hasPart": parts})
        self.entities["./"]["hasPart"].append(ref(item_id))
        return item_id

    def _file(self, path: Path, **properties) -> dict:
        relative = path.resolve().relative_to(self.root.resolve())
        node = {
            "@id": file_id(relative),
            "@type": "File",
            "name": path.name,
            "encodingFormat": ENCODING_FORMATS.get(path.suffix.lower(), "application/octet-stream"),
            "contentSize": str(path.stat().st_size),
            **properties,
        }
        if self.checksums:
            node["sha256"] = sha256(path)
        self._add(node)
        return ref(node["@id"])

    def to_dict(self) -> dict:
        """The crate as JSON-LD, in reading order.

        RO-Crate requires flattened JSON-LD (no nested nodes), and the ELN format
        forbids Datasets inside Datasets, so the hierarchy lives in the `hasPart`
        links. To keep the file readable, the graph is ordered: descriptor, root,
        every item Dataset, then all the Files, then the publisher, software etc.

        """
        nodes = self.entities
        items = [nodes[p["@id"]] for p in nodes["./"]["hasPart"]]
        files = [n for n in nodes.values() if n["@type"] == "File"]
        first = [nodes[METADATA_FILE], nodes["./"], *items, *files]
        seen = {id(n) for n in first}
        rest = [n for n in nodes.values() if id(n) not in seen]
        return {"@context": CONTEXT, "@graph": first + rest}

    def write(self, path: Path | None = None) -> Path:
        """Check, then write the index (by default to `<root>/ro-crate-metadata.json`)."""
        path = Path(path) if path else self.root / METADATA_FILE
        problems = validate(self.to_dict(), self.root)
        if problems:
            raise ValueError("Invalid crate:\n  " + "\n  ".join(problems[:20]))
        write_json(path, self.to_dict())
        return path


def read_items(path: Path) -> list[tuple[dict, Path, dict]]:
    """Read a crate back: `(dataset node, folder, sidecar)` for each item, in order.

    `path` is the crate's `ro-crate-metadata.json` (or the folder holding it).

    """
    path = Path(path)
    if path.is_dir():
        path = path / METADATA_FILE
    root = path.parent
    nodes = {n["@id"]: n for n in json.loads(path.read_text())["@graph"]}
    items = []
    for part in nodes["./"].get("hasPart", []):
        node = nodes[part["@id"]]
        folder = root / id_to_path(node["@id"])
        sidecar = folder / SIDECAR
        items.append((node, folder, json.loads(sidecar.read_text()) if sidecar.exists() else {}))
    return items


def validate(data: dict, root: Path | None = None) -> list[str]:
    """Check an index against the RO-Crate/ELN rules above; returns the problems."""
    problems = []
    nodes: dict[str, dict] = {}
    for node in data.get("@graph", []):
        if node.get("@id") in nodes:
            problems.append(f"duplicate @id {node.get('@id')}")
        nodes[node.get("@id")] = node
    descriptor = nodes.get(METADATA_FILE)
    if not descriptor or descriptor.get("about") != ref("./"):
        problems.append("missing metadata descriptor about ./")
    elif descriptor.get("sdPublisher", {}).get("@id") not in nodes:
        problems.append("sdPublisher is not an entity in the graph")
    if "./" not in nodes:
        return problems + ["missing root dataset ./"]

    def types(n):
        t = n.get("@type")
        return t if isinstance(t, list) else [t]

    items = [p["@id"] for p in nodes["./"].get("hasPart", [])]
    datasets = {i for i, n in nodes.items() if "Dataset" in types(n) and i != "./"}
    for i in sorted(datasets - set(items)):
        problems.append(f"Dataset {i} is not in the root's hasPart")
    in_items = set()
    for i in items:
        node = nodes.get(i)
        if node is None or "Dataset" not in types(node):
            problems.append(f"./ hasPart {i}, which is not a Dataset in the graph")
            continue
        if root is not None and not (Path(root) / id_to_path(i)).is_dir():
            problems.append(f"Dataset {i} is not a folder under {root}")
        for part in node.get("hasPart", []):
            if part["@id"] in datasets:
                problems.append(f"Dataset {i} contains Dataset {part['@id']} (not allowed in .eln)")
            if part["@id"] in in_items:
                problems.append(f"{part['@id']} belongs to more than one item")
            in_items.add(part["@id"])
    for i, node in nodes.items():
        if "File" not in types(node):
            continue
        if i not in in_items:
            problems.append(f"File {i} is not part of any item")
        for key in ("name", "encodingFormat", "contentSize"):
            if key not in node:
                problems.append(f"File {i} has no {key}")
        if root is not None and not (Path(root) / id_to_path(i)).is_file():
            problems.append(f"File {i} does not exist under {root}")
    return problems
