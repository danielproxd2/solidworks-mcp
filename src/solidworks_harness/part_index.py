"""PDM-lite: a LOCAL, on-prem part-knowledge index over a folder of parts.

Answers the shop question "have we built something like this before?" — a
designer gets a drawing for a Ø40 shaft with a keyway and asks the library for
near-matches instead of remodeling from scratch.

Hard product constraints honored BY CONSTRUCTION:
  - The store is a local SQLite file living INSIDE the indexed parts folder.
    Nothing here opens a socket; geometry and anything derived from it never
    leaves the host.
  - Populated exclusively from the existing READ-ONLY client surface
    (get_active_part_info / get_bounding_box / get_mass_properties /
    list_faces) — no new geometry capability, just persistence over reads.
  - The index file must never enter the repo (gitignored); it is derived
    from customer geometry.

Free-text queries: text is normalized (lowercase, accents stripped) and
AND-matched per token against filename + part name + notes, so
"shaft keyway" finds "Shaft_Keyway_v3.SLDPRT".
"""

from __future__ import annotations

import json
import ntpath
import os
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from solidworks_harness.settings import prefer_existing
from solidworks_harness.solidworks import SolidWorksError
from solidworks_harness.verification import enumerate_bores, without_fillet_faces

#: Index filename, created inside the indexed folder (NOT the repo).
INDEX_FILENAME = "solidworks_harness_index.sqlite"
_LEGACY_INDEX_FILENAME = "mcp_cad_index.sqlite"


def index_path(folder: Path) -> Path:
    """The folder's index file; one made before the rename is still used."""
    return prefer_existing(folder / INDEX_FILENAME, folder / _LEGACY_INDEX_FILENAME)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS parts (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    filename TEXT NOT NULL,
    mtime REAL NOT NULL,
    size_bytes INTEGER,
    part_name TEXT DEFAULT '',
    bbox_x_mm REAL, bbox_y_mm REAL, bbox_z_mm REAL,
    mass_g REAL, volume_mm3 REAL,
    feature_count INTEGER, cut_count INTEGER, bore_count INTEGER,
    notes TEXT DEFAULT '',
    search_text TEXT DEFAULT '',
    indexed_at TEXT NOT NULL,
    snapshot_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bores (
    part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    diameter_mm REAL,
    through INTEGER,
    split INTEGER
);
CREATE INDEX IF NOT EXISTS idx_bores_part ON bores(part_id);
CREATE INDEX IF NOT EXISTS idx_bores_dia ON bores(diameter_mm);
"""

# Built feature types that remove material (mirrors drawing_ir._CUT_BUILT_TYPES
# without importing a private name into the schema layer).
_CUT_TYPES = {"hole_wizard", "cut_extrude", "cut_revolve", "cut_sweep"}


def normalize_text(text: str) -> str:
    """Lowercase + strip accents/diacritics, so accents never decide a match."""
    decomposed = unicodedata.normalize("NFD", str(text or "").lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def snapshot_from_client(client: Any) -> dict:
    """One read-only snapshot of the ACTIVE document, for indexing.

    Deliberately cheap (no per-feature describe_feature round-trips): part
    name, feature names/types, counts, bbox, mass/volume, and the
    geometry-first bore inventory. Reads degrade gracefully — a part whose
    mass or faces can't be read still indexes with those fields None/empty.
    """
    part = client.get_active_part_info()
    bbox = None
    body_box_mm = None
    try:
        bb = client.get_bounding_box()
        bbox = [float(v) for v in bb["size_mm"]]
        body_box_mm = list(bb["min_mm"]) + list(bb["max_mm"])
    except Exception:
        pass
    mass_g = volume_mm3 = None
    try:
        mp = client.get_mass_properties()
        mass_g = float(mp["mass_g"])
        volume_mm3 = float(mp["volume_mm3"])
    except Exception:
        pass
    faces = None
    try:
        faces = client.list_faces()
    except Exception:
        pass
    bores = enumerate_bores(without_fillet_faces(faces, part.features), body_box_mm)
    features = [{"name": f.name, "type": f.type} for f in part.features]
    return {
        "part_name": part.name,
        "bbox_size_mm": bbox,
        "mass_g": mass_g,
        "volume_mm3": volume_mm3,
        "feature_count": len(features),
        "cut_count": sum(1 for f in features if f["type"] in _CUT_TYPES),
        "features": features,
        "bores": bores,
    }


class PartIndex:
    """Thin wrapper over the local SQLite store. One instance per db path;
    every public method opens/commits/closes its own transaction, so there is
    no long-lived lock on the file."""

    def __init__(self, db_path: str | os.PathLike):
        self.db_path = str(db_path)
        with self._connect() as con:
            con.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    # -- write side ------------------------------------------------------------

    def needs_update(self, path: str, mtime: float, size_bytes: int) -> bool:
        """True when `path` is absent or its (mtime, size) changed since the
        last indexing — the skip-unchanged signal for incremental re-index."""
        with self._connect() as con:
            row = con.execute(
                "SELECT mtime, size_bytes FROM parts WHERE path = ?", (str(path),)
            ).fetchone()
        if row is None:
            return True
        return abs(row["mtime"] - mtime) > 1e-6 or row["size_bytes"] != size_bytes

    def upsert_part(
        self,
        path: str,
        mtime: float,
        size_bytes: int,
        snapshot: dict,
        notes: str = "",
    ) -> int:
        """Insert or replace one part's snapshot; returns the part row id."""
        filename = Path(path).name
        bbox = snapshot.get("bbox_size_mm") or [None, None, None]
        bores = snapshot.get("bores") or []
        search = normalize_text(
            " ".join((filename, snapshot.get("part_name") or "", notes))
        )
        with self._connect() as con:
            con.execute(
                """
                INSERT INTO parts (path, filename, mtime, size_bytes, part_name,
                    bbox_x_mm, bbox_y_mm, bbox_z_mm, mass_g, volume_mm3,
                    feature_count, cut_count, bore_count, notes, search_text,
                    indexed_at, snapshot_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    filename=excluded.filename, mtime=excluded.mtime,
                    size_bytes=excluded.size_bytes, part_name=excluded.part_name,
                    bbox_x_mm=excluded.bbox_x_mm, bbox_y_mm=excluded.bbox_y_mm,
                    bbox_z_mm=excluded.bbox_z_mm, mass_g=excluded.mass_g,
                    volume_mm3=excluded.volume_mm3,
                    feature_count=excluded.feature_count,
                    cut_count=excluded.cut_count, bore_count=excluded.bore_count,
                    notes=CASE WHEN excluded.notes != '' THEN excluded.notes
                               ELSE parts.notes END,
                    search_text=excluded.search_text,
                    indexed_at=excluded.indexed_at,
                    snapshot_json=excluded.snapshot_json
                """,
                (
                    str(path), filename, mtime, size_bytes,
                    snapshot.get("part_name") or "",
                    bbox[0], bbox[1], bbox[2],
                    snapshot.get("mass_g"), snapshot.get("volume_mm3"),
                    snapshot.get("feature_count"), snapshot.get("cut_count"),
                    len(bores), notes, search,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    json.dumps(snapshot, ensure_ascii=False),
                ),
            )
            part_id = con.execute(
                "SELECT id FROM parts WHERE path = ?", (str(path),)
            ).fetchone()["id"]
            if not notes:
                # The upsert preserved the old notes COLUMN but overwrote
                # search_text with a value computed WITHOUT them — recompute so
                # preserved notes stay searchable.
                row = con.execute(
                    "SELECT notes FROM parts WHERE id = ?", (part_id,)
                ).fetchone()
                kept = (row["notes"] or "") if row else ""
                if kept:
                    con.execute(
                        "UPDATE parts SET search_text = ? WHERE id = ?",
                        (
                            normalize_text(" ".join((
                                filename,
                                snapshot.get("part_name") or "",
                                kept,
                            ))),
                            part_id,
                        ),
                    )
            con.execute("DELETE FROM bores WHERE part_id = ?", (part_id,))
            con.executemany(
                "INSERT INTO bores (part_id, diameter_mm, through, split) "
                "VALUES (?, ?, ?, ?)",
                [
                    (
                        part_id,
                        b.get("diameter_mm"),
                        None if b.get("through") is None else int(bool(b["through"])),
                        int(bool(b.get("split"))),
                    )
                    for b in bores
                ],
            )
            con.commit()
        return int(part_id)

    def remove_missing(self, present_paths: list[str]) -> int:
        """Drop index rows whose file no longer exists in the folder walk.
        Returns the number of rows removed."""
        present = {str(p) for p in present_paths}
        with self._connect() as con:
            rows = con.execute("SELECT id, path FROM parts").fetchall()
            stale = [r["id"] for r in rows if r["path"] not in present]
            for pid in stale:
                con.execute("DELETE FROM parts WHERE id = ?", (pid,))
            con.commit()
        return len(stale)

    # -- read side ---------------------------------------------------------------

    def query(
        self,
        *,
        text: str | None = None,
        bore_diameter_mm: float | None = None,
        diameter_tol_mm: float = 0.5,
        min_mass_g: float | None = None,
        max_mass_g: float | None = None,
        fits_envelope_mm: list[float] | None = None,
        limit: int = 10,
    ) -> list[dict]:
        """Structured + free-text query over the index. All filters AND together.

        - text: normalized tokens, EVERY token must appear in filename/part
          name/notes (accent- and case-insensitive).
        - bore_diameter_mm: part must contain a bore within ±diameter_tol_mm.
        - min/max_mass_g: mass window.
        - fits_envelope_mm: [x, y, z] stock envelope; matches parts whose bbox
          fits inside in SOME axis order (orientation-agnostic: both sorted
          descending, compared elementwise).
        """
        sql = ["SELECT DISTINCT p.* FROM parts p"]
        where: list[str] = []
        args: list[Any] = []
        if bore_diameter_mm is not None:
            sql.append("JOIN bores b ON b.part_id = p.id")
            where.append("b.diameter_mm BETWEEN ? AND ?")
            args += [
                float(bore_diameter_mm) - float(diameter_tol_mm),
                float(bore_diameter_mm) + float(diameter_tol_mm),
            ]
        if min_mass_g is not None:
            where.append("p.mass_g >= ?")
            args.append(float(min_mass_g))
        if max_mass_g is not None:
            where.append("p.mass_g <= ?")
            args.append(float(max_mass_g))
        for token in normalize_text(text or "").split():
            # % and _ are LIKE wildcards ('shaft_key' would also match
            # 'shaftXkey') — escape them so tokens match literally.
            escaped = (token.replace("\\", "\\\\")
                       .replace("%", r"\%").replace("_", r"\_"))
            where.append(r"p.search_text LIKE ? ESCAPE '\'")
            args.append(f"%{escaped}%")
        if where:
            sql.append("WHERE " + " AND ".join(where))
        sql.append("ORDER BY p.filename")
        with self._connect() as con:
            rows = con.execute(" ".join(sql), args).fetchall()

        out: list[dict] = []
        env = (
            sorted((float(v) for v in fits_envelope_mm), reverse=True)
            if fits_envelope_mm
            else None
        )
        for r in rows:
            if env is not None:
                dims = [r["bbox_x_mm"], r["bbox_y_mm"], r["bbox_z_mm"]]
                if any(d is None for d in dims):
                    continue  # unmeasured bbox can't claim to fit
                if any(
                    d > e + 1e-6
                    for d, e in zip(sorted(map(float, dims), reverse=True), env)
                ):
                    continue
            snapshot = json.loads(r["snapshot_json"])
            out.append(
                {
                    "path": r["path"],
                    "filename": r["filename"],
                    "part_name": r["part_name"],
                    "bbox_size_mm": [r["bbox_x_mm"], r["bbox_y_mm"], r["bbox_z_mm"]],
                    "mass_g": r["mass_g"],
                    "feature_count": r["feature_count"],
                    "cut_count": r["cut_count"],
                    "bore_count": r["bore_count"],
                    "bores": snapshot.get("bores") or [],
                    "notes": r["notes"],
                    "indexed_at": r["indexed_at"],
                }
            )
            if len(out) >= int(limit):
                break
        return out

    def stats(self) -> dict:
        with self._connect() as con:
            n = con.execute("SELECT COUNT(*) AS n FROM parts").fetchone()["n"]
            nb = con.execute("SELECT COUNT(*) AS n FROM bores").fetchone()["n"]
        return {"parts": int(n), "bores": int(nb), "db_path": self.db_path}


def iter_part_files(folder: str | os.PathLike) -> list[Path]:
    """All .sldprt files under `folder` (recursive), skipping SolidWorks
    lock/temp files (~$...). Sorted for deterministic indexing order."""
    root = Path(folder)
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file()
        and p.suffix.lower() == ".sldprt"
        and not p.name.startswith("~$")
    )


def iter_doc_files(
    folder: str | os.PathLike,
    suffixes: Iterable[str],
    *,
    recurse: bool = True,
    exclude: Iterable[str] = (),
) -> list[Path]:
    """All documents under `folder` whose suffix is in `suffixes` (e.g.
    {'.sldprt', '.sldasm', '.slddrw'}), skipping SolidWorks lock/temp files
    (~$...) and any path containing an `exclude` substring. Sorted for
    deterministic batch order (a dry-run preview row maps 1:1 to its later apply
    row only if both passes walk the identical order). `recurse=False` lists only
    the top level.

    Generalizes `iter_part_files` for the batch automation lane, which also
    targets assemblies (.sldasm) and drawings (.slddrw); `iter_part_files`
    remains the .sldprt-only special case used by the part index."""
    root = Path(folder)
    wanted = {
        (s if s.startswith(".") else "." + s).lower() for s in suffixes
    }
    excludes = tuple(exclude)
    walker = root.rglob("*") if recurse else root.glob("*")
    return sorted(
        p
        for p in walker
        if p.is_file()
        and p.suffix.lower() in wanted
        and not p.name.startswith("~$")
        and not any(x in str(p) for x in excludes)
    )


class DocumentOpenInSolidWorks(SolidWorksError):
    """A folder walk found the file already open in SolidWorks and left it
    untouched (see `ensure_not_open`)."""


def ensure_not_open(client: Any, path: str) -> None:
    """Raise `DocumentOpenInSolidWorks` if SolidWorks already holds `path` (the
    designer's own doc, maybe with unsaved edits). Folder walkers (index_folder,
    the batch lane) open → read → force-close each file; on an already-open file
    OpenDoc6 re-activates the designer's doc and that force-close would QuitDoc
    it — silent loss of their work, even from a dry-run preview. So a walker
    only ever closes what it opened itself. A probe failure propagates as-is:
    the caller reports the file and never opens it (fail closed)."""
    if client.is_document_open(path):
        name = ntpath.basename(str(path))   # SW paths are Windows paths
        raise DocumentOpenInSolidWorks(
            f"{name} is open in SolidWorks — save/close it first (a folder "
            "walk never closes or discards a document you already had open).")


def index_folder(
    client: Any,
    folder: str | os.PathLike,
    *,
    rebuild: bool = False,
    max_parts: int = 500,
) -> dict:
    """Walk `folder`, open each part SERIALLY in the client, snapshot it, close
    it, and upsert into the folder's local index. Incremental by default:
    unchanged files (same mtime+size) are skipped; `rebuild=True` re-reads all.

    SW COM is single-process — parts are opened one at a time, and each one is
    closed (force=True: indexing reads never intend to keep changes) before the
    next opens. A part already open in SW is never opened or closed here (see
    `ensure_not_open`) — it lands in `failed` and is retried on the next run.
    Per-file failures are collected, not fatal."""
    root = Path(folder)
    if not root.is_dir():
        raise ValueError(f"folder does not exist or is not a directory: {folder}")
    index = PartIndex(index_path(root))
    files = iter_part_files(root)
    indexed: list[str] = []
    skipped: list[str] = []
    failed: list[dict] = []
    for path in files[: int(max_parts)]:
        st = path.stat()
        if not rebuild and not index.needs_update(str(path), st.st_mtime, st.st_size):
            skipped.append(path.name)
            continue
        try:
            ensure_not_open(client, str(path))   # never QuitDoc the designer's doc
            client.open_document(str(path))
            try:
                snapshot = snapshot_from_client(client)
            finally:
                client.close_active_document(force=True)
            index.upsert_part(str(path), st.st_mtime, st.st_size, snapshot)
            indexed.append(path.name)
        except Exception as exc:  # per-file: collect and continue
            failed.append({"file": path.name, "error": str(exc)})
    removed = index.remove_missing([str(p) for p in files])
    return {
        "folder": str(root),
        "indexed": len(indexed),
        "skipped_unchanged": len(skipped),
        "removed_stale": removed,
        "failed": failed,
        "truncated_at_max_parts": len(files) > int(max_parts),
        **index.stats(),
    }
