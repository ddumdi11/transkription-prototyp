#!/usr/bin/env python3
"""Persist and explicitly decide transcript quality-review candidates."""

from __future__ import annotations

import argparse
import hashlib
import json
from math import isfinite
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Iterable

from analyze_segment_quality import find_suspicious_segments
from inbox_watcher import open_state
from segment_metadata import load_segment_metadata


DEFAULT_STATE = Path(".inbox-watcher/state.sqlite3")
REVIEW_STATUSES = {"PENDING", "CONFIRMED", "DISMISSED"}
ISSUE_TYPES = {
    "BOUNDARY_ERROR",
    "WORD_ERROR",
    "OMISSION",
    "HALLUCINATION",
    "OTHER",
}
CURATION_ACTIONS = {"REPLACE", "DELETE"}
TEXT_ISSUES = {"WORD_ERROR", "OMISSION", "HALLUCINATION", "OTHER"}
MANUAL_REVIEW_FLAG = "manual_selection"


def ensure_quality_state(db: sqlite3.Connection) -> None:
    """Create persistent QA state without changing transcript data."""
    # This helper has always committed its work.  End a caller transaction first
    # so BEGIN IMMEDIATE can serialize schema inspection and migration.
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(
            """CREATE TABLE IF NOT EXISTS quality_reviews (
            drive_id TEXT NOT NULL,
            segment_id TEXT NOT NULL,
            candidate_hash TEXT NOT NULL,
            is_current INTEGER NOT NULL CHECK (is_current IN (0, 1)),
            status TEXT NOT NULL
                CHECK (status IN ('PENDING', 'CONFIRMED', 'DISMISSED')),
            candidate_origin TEXT NOT NULL DEFAULT 'AUTOMATIC'
                CHECK (candidate_origin IN ('AUTOMATIC', 'MANUAL')),
            flags_json TEXT NOT NULL,
            issue_types_json TEXT NOT NULL DEFAULT '[]',
            segment_start REAL NOT NULL,
            segment_end REAL NOT NULL,
            segment_text TEXT NOT NULL,
            chars_per_second REAL,
            note TEXT,
            confirmed_text TEXT,
            speaker_intent TEXT,
            curation_action TEXT,
            curated_text TEXT,
            curated_at REAL,
            candidate_transcript_sha256 TEXT,
            transcript_sha256 TEXT,
            first_detected_at REAL NOT NULL,
            last_detected_at REAL NOT NULL,
            decided_at REAL,
            PRIMARY KEY (drive_id, segment_id, candidate_hash)
        )"""
        )
        columns = {
            str(row[1]) for row in db.execute("PRAGMA table_info(quality_reviews)")
        }
        if "transcript_sha256" not in columns:
            db.execute(
                "ALTER TABLE quality_reviews ADD COLUMN transcript_sha256 TEXT"
            )
        if "candidate_origin" not in columns:
            db.execute(
                "ALTER TABLE quality_reviews ADD COLUMN candidate_origin TEXT "
                "NOT NULL DEFAULT 'AUTOMATIC' "
                "CHECK (candidate_origin IN ('AUTOMATIC', 'MANUAL'))"
            )
        if "candidate_transcript_sha256" not in columns:
            db.execute(
                "ALTER TABLE quality_reviews "
                "ADD COLUMN candidate_transcript_sha256 TEXT"
            )
        if "curation_action" not in columns:
            db.execute(
                "ALTER TABLE quality_reviews ADD COLUMN curation_action TEXT"
            )
        if "curated_text" not in columns:
            db.execute("ALTER TABLE quality_reviews ADD COLUMN curated_text TEXT")
            db.execute(
                """UPDATE quality_reviews
                   SET curated_text=confirmed_text
                   WHERE curation_action='REPLACE' AND confirmed_text IS NOT NULL"""
            )
        if "curated_at" not in columns:
            db.execute("ALTER TABLE quality_reviews ADD COLUMN curated_at REAL")
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS quality_reviews_current_idx
               ON quality_reviews(drive_id, segment_id) WHERE is_current = 1"""
        )
        db.execute(
            """CREATE INDEX IF NOT EXISTS quality_reviews_status_idx
               ON quality_reviews(status, is_current, first_detected_at)"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS quality_review_curation_revisions (
            drive_id TEXT NOT NULL,
            segment_id TEXT NOT NULL,
            candidate_hash TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision >= 1),
            previous_action TEXT NOT NULL
                CHECK (previous_action IN ('REPLACE', 'DELETE')),
            previous_text TEXT,
            action TEXT NOT NULL CHECK (action IN ('REPLACE', 'DELETE')),
            curated_text TEXT,
            transcript_sha256 TEXT NOT NULL,
            note TEXT NOT NULL,
            revised_at REAL NOT NULL,
            PRIMARY KEY (drive_id, segment_id, candidate_hash, revision)
        )"""
        )
    except Exception:
        db.rollback()
        raise
    else:
        db.commit()


def _candidate_material(candidate: dict[str, Any]) -> dict[str, Any]:
    required_strings = ("id", "raw_text", "text")
    if any(not isinstance(candidate.get(field), str) for field in required_strings):
        raise ValueError("QA-Kandidat enthält ungültige Segmenttexte")
    flags = candidate.get("flags")
    if (
        not isinstance(flags, list)
        or not flags
        or not all(isinstance(flag, str) and flag.strip() for flag in flags)
    ):
        raise ValueError("QA-Kandidat benötigt mindestens ein gültiges Prüfsignal")
    start = candidate.get("start")
    end = candidate.get("end")
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, (int, float))
        or not isinstance(end, (int, float))
        or not isfinite(float(start))
        or not isfinite(float(end))
        or float(start) < 0
        or float(end) < float(start)
    ):
        raise ValueError("QA-Kandidat enthält ungültige Segmentzeiten")
    density = candidate.get("chars_per_second")
    if density is not None and (
        isinstance(density, bool)
        or not isinstance(density, (int, float))
        or not isfinite(float(density))
        or float(density) < 0
    ):
        raise ValueError("QA-Kandidat enthält ungültige Textdichte")
    return {
        "id": candidate["id"],
        "start": float(start),
        "end": float(end),
        "raw_text": candidate["raw_text"],
        "text": candidate["text"],
        "flags": sorted(set(flags)),
        "chars_per_second": float(density) if density is not None else None,
    }


def _validate_transcript_sha256(value: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("Transkript-SHA-256 ist ungültig")
    return value


def candidate_hash(candidate: dict[str, Any], transcript_sha256: str) -> str:
    """Bind a human decision to one detector result and transcript version."""
    encoded = json.dumps(
        {
            "candidate": _candidate_material(candidate),
            "transcript_sha256": _validate_transcript_sha256(transcript_sha256),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def sync_quality_candidates(
    db: sqlite3.Connection,
    drive_id: str,
    candidates: Iterable[dict[str, Any]],
    *,
    transcript_sha256: str,
    segment_transcript_sha256: str,
    now: float | None = None,
) -> list[sqlite3.Row]:
    """Install the current detector results while retaining decision history."""
    if not isinstance(drive_id, str) or not drive_id.strip():
        raise ValueError("Drive-ID darf nicht leer sein")
    current_hash = _validate_transcript_sha256(transcript_sha256)
    source_hash = _validate_transcript_sha256(segment_transcript_sha256)
    if source_hash != current_hash:
        raise ValueError(
            "Segmentdatei gehört nicht zur aktuellen Transkriptversion; "
            "Segmentdatei neu erzeugen"
        )
    ensure_quality_state(db)
    moment = time.time() if now is None else now
    prepared: list[tuple[dict[str, Any], str]] = []
    seen_ids: set[str] = set()
    for candidate in candidates:
        material = _candidate_material(candidate)
        segment_id = material["id"]
        if segment_id in seen_ids:
            raise ValueError(f"Doppelte QA-Segment-ID: {segment_id}")
        seen_ids.add(segment_id)
        prepared.append((material, candidate_hash(candidate, source_hash)))

    with db:
        db.execute(
            """UPDATE quality_reviews SET is_current=0
               WHERE drive_id=? AND is_current=1
                 AND (candidate_origin='AUTOMATIC'
                      OR candidate_transcript_sha256 IS NULL
                      OR candidate_transcript_sha256<>?)""",
            (drive_id, current_hash),
        )
        for material, fingerprint in prepared:
            manual = db.execute(
                """SELECT * FROM quality_reviews
                   WHERE drive_id=? AND segment_id=? AND is_current=1
                     AND candidate_origin='MANUAL'""",
                (drive_id, material["id"]),
            ).fetchone()
            if manual is not None:
                if not _stored_segment_material_matches(manual, material):
                    raise ValueError(
                        "Aktueller manueller QA-Kandidat enthält "
                        "abweichendes Segmentmaterial"
                    )
                continue
            existing = db.execute(
                """SELECT 1 FROM quality_reviews
                   WHERE drive_id=? AND segment_id=? AND candidate_hash=?""",
                (drive_id, material["id"], fingerprint),
            ).fetchone()
            if existing:
                db.execute(
                    """UPDATE quality_reviews
                       SET is_current=1, last_detected_at=?
                       WHERE drive_id=? AND segment_id=? AND candidate_hash=?""",
                    (moment, drive_id, material["id"], fingerprint),
                )
                continue
            db.execute(
                """INSERT INTO quality_reviews
                   (drive_id, segment_id, candidate_hash, is_current, status,
                    candidate_origin, flags_json, issue_types_json,
                    segment_start, segment_end,
                    segment_text, chars_per_second, candidate_transcript_sha256,
                    first_detected_at, last_detected_at)
                   VALUES (?, ?, ?, 1, 'PENDING', 'AUTOMATIC', ?, '[]',
                           ?, ?, ?, ?, ?, ?, ?)""",
                (
                    drive_id,
                    material["id"],
                    fingerprint,
                    json.dumps(material["flags"], ensure_ascii=False),
                    material["start"],
                    material["end"],
                    material["text"],
                    material["chars_per_second"],
                    source_hash,
                    moment,
                    moment,
                ),
            )
    return list(db.execute(
        """SELECT * FROM quality_reviews
           WHERE drive_id=? AND is_current=1
             AND candidate_origin='AUTOMATIC'
           ORDER BY segment_start, segment_id""",
        (drive_id,),
    ))


def manual_candidate_from_payload(
    payload: dict[str, Any], segment_id: str
) -> dict[str, Any]:
    """Build one explicit review candidate from validated segment metadata."""
    if not isinstance(segment_id, str) or not segment_id.strip():
        raise ValueError("Manuelle Segment-ID darf nicht leer sein")
    candidates = [
        candidate
        for candidate in find_suspicious_segments(
            payload, selected_ids={segment_id}
        )
        if candidate["id"] == segment_id
    ]
    if len(candidates) != 1:
        raise ValueError(f"Segment-ID nicht eindeutig gefunden: {segment_id}")
    candidate = dict(candidates[0])
    candidate["flags"] = sorted(
        set(candidate["flags"]) | {MANUAL_REVIEW_FLAG}
    )
    return candidate


def _stored_segment_material_matches(
    row: sqlite3.Row, material: dict[str, Any]
) -> bool:
    """Check identity fields that are persisted for one reviewed segment."""
    return (
        row["segment_text"] == material["text"]
        and float(row["segment_start"]) == material["start"]
        and float(row["segment_end"]) == material["end"]
    )


def register_manual_quality_candidate(
    db: sqlite3.Connection,
    drive_id: str,
    candidate: dict[str, Any],
    *,
    transcript_sha256: str,
    segment_transcript_sha256: str,
    now: float | None = None,
) -> tuple[sqlite3.Row, bool]:
    """Register one selected segment without replacing detector results."""
    if not isinstance(drive_id, str) or not drive_id.strip():
        raise ValueError("Drive-ID darf nicht leer sein")
    current_hash = _validate_transcript_sha256(transcript_sha256)
    source_hash = _validate_transcript_sha256(segment_transcript_sha256)
    if source_hash != current_hash:
        raise ValueError(
            "Segmentdatei gehört nicht zur aktuellen Transkriptversion; "
            "Segmentdatei neu erzeugen"
        )
    material = _candidate_material(candidate)
    if MANUAL_REVIEW_FLAG not in material["flags"]:
        raise ValueError("Manueller QA-Kandidat trägt kein Auswahlsignal")
    fingerprint = candidate_hash(candidate, source_hash)
    moment = time.time() if now is None else now
    ensure_quality_state(db)

    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(
            """UPDATE quality_reviews SET is_current=0
               WHERE drive_id=? AND is_current=1
                 AND (candidate_transcript_sha256 IS NULL
                      OR candidate_transcript_sha256<>?)""",
            (drive_id, current_hash),
        )
        existing = db.execute(
            """SELECT * FROM quality_reviews
               WHERE drive_id=? AND segment_id=? AND is_current=1""",
            (drive_id, material["id"]),
        ).fetchone()
        if existing is not None:
            if existing["candidate_transcript_sha256"] != current_hash:
                raise RuntimeError(
                    "Aktueller QA-Kandidat hat nach Versionsbereinigung "
                    "eine unerwartete Transkriptversion"
                )
            if not _stored_segment_material_matches(existing, material):
                raise ValueError(
                    "Aktueller QA-Kandidat enthält abweichendes "
                    "Segmentmaterial"
                )
            changed = existing["candidate_origin"] != "MANUAL"
            if changed:
                db.execute(
                    """UPDATE quality_reviews
                       SET candidate_origin='MANUAL', last_detected_at=?
                       WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                         AND is_current=1""",
                    (
                        moment,
                        drive_id,
                        existing["segment_id"],
                        existing["candidate_hash"],
                    ),
                )
            row = db.execute(
                """SELECT * FROM quality_reviews
                   WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                     AND is_current=1""",
                (
                    drive_id,
                    existing["segment_id"],
                    existing["candidate_hash"],
                ),
            ).fetchone()
            if row is None:
                raise RuntimeError(
                    "Manuelle Markierung des QA-Kandidaten fehlgeschlagen"
                )
            db.commit()
            return row, changed

        historical = list(db.execute(
            """SELECT * FROM quality_reviews
               WHERE drive_id=? AND segment_id=?
                 AND candidate_origin='MANUAL'
                 AND candidate_transcript_sha256=? AND is_current=0
               ORDER BY CASE WHEN candidate_hash=? THEN 0 ELSE 1 END,
                        last_detected_at DESC""",
            (drive_id, material["id"], current_hash, fingerprint),
        ))
        reusable = next(
            (
                row for row in historical
                if _stored_segment_material_matches(row, material)
            ),
            None,
        )
        if reusable is not None:
            db.execute(
                """UPDATE quality_reviews
                   SET is_current=1, last_detected_at=?
                   WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                     AND is_current=0""",
                (
                    moment,
                    drive_id,
                    reusable["segment_id"],
                    reusable["candidate_hash"],
                ),
            )
            row = db.execute(
                """SELECT * FROM quality_reviews
                   WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                     AND is_current=1""",
                (
                    drive_id,
                    reusable["segment_id"],
                    reusable["candidate_hash"],
                ),
            ).fetchone()
            if row is None:
                raise RuntimeError(
                    "Historischer QA-Kandidat wurde nicht reaktiviert"
                )
            db.commit()
            return row, True
        db.execute(
            """INSERT INTO quality_reviews
               (drive_id, segment_id, candidate_hash, is_current, status,
                candidate_origin, flags_json, issue_types_json,
                segment_start, segment_end, segment_text, chars_per_second,
                candidate_transcript_sha256, first_detected_at, last_detected_at)
               VALUES (?, ?, ?, 1, 'PENDING', 'MANUAL', ?, '[]',
                       ?, ?, ?, ?, ?, ?, ?)""",
            (
                drive_id,
                material["id"],
                fingerprint,
                json.dumps(material["flags"], ensure_ascii=False),
                material["start"],
                material["end"],
                material["text"],
                material["chars_per_second"],
                source_hash,
                moment,
                moment,
            ),
        )
        row = db.execute(
            """SELECT * FROM quality_reviews
               WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                 AND is_current=1""",
            (drive_id, material["id"], fingerprint),
        ).fetchone()
        if row is None:
            raise RuntimeError("Manueller QA-Kandidat wurde nicht gespeichert")
    except Exception:
        db.rollback()
        raise
    else:
        db.commit()
        return row, True


def current_quality_reviews(
    db: sqlite3.Connection,
    *,
    status: str | None = None,
    drive_id: str | None = None,
) -> list[sqlite3.Row]:
    clauses = ["is_current=1"]
    values: list[str] = []
    if status is not None:
        if status not in REVIEW_STATUSES:
            raise ValueError(f"Unbekannter QA-Status: {status}")
        clauses.append("status=?")
        values.append(status)
    if drive_id is not None:
        clauses.append("drive_id=?")
        values.append(drive_id)
    return list(db.execute(
        f"""SELECT * FROM quality_reviews WHERE {' AND '.join(clauses)}
            ORDER BY first_detected_at, drive_id, segment_start, segment_id""",
        values,
    ))


def transcript_sha256_for_drive(db: sqlite3.Connection, drive_id: str) -> str:
    """Hash the current local transcript associated with one pipeline job."""
    row = db.execute(
        "SELECT transcript_path FROM transcription_jobs WHERE drive_id=?",
        (drive_id,),
    ).fetchone()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        raise ValueError(f"Transkriptpfad fehlt für {drive_id}")
    path = Path(row[0])
    if not path.is_file():
        raise ValueError(f"Lokales Transkript fehlt für {drive_id}: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def decide_quality_review(
    db: sqlite3.Connection,
    drive_id: str,
    segment_id: str,
    fingerprint: str,
    status: str,
    *,
    transcript_sha256: str,
    issue_types: Iterable[str] = (),
    note: str | None = None,
    confirmed_text: str | None = None,
    speaker_intent: str | None = None,
    now: float | None = None,
) -> bool:
    """Persist one exact, conflict-detecting human decision."""
    if status not in {"CONFIRMED", "DISMISSED"}:
        raise ValueError("Entscheidung muss CONFIRMED oder DISMISSED sein")
    issues = sorted(set(issue_types))
    unknown = set(issues) - ISSUE_TYPES
    if unknown:
        raise ValueError(f"Unbekannte Fehlerart: {', '.join(sorted(unknown))}")
    if status == "CONFIRMED" and not issues:
        raise ValueError("CONFIRMED benötigt mindestens eine Fehlerart")
    if status == "DISMISSED" and issues:
        raise ValueError("DISMISSED darf keine Fehlerart tragen")
    if status == "DISMISSED" and (confirmed_text is not None or speaker_intent is not None):
        raise ValueError(
            "DISMISSED darf keinen bestätigten Text oder Sprecherintention tragen"
        )
    current_hash = _validate_transcript_sha256(transcript_sha256)
    decision = {
        "status": status,
        "issue_types_json": json.dumps(issues, ensure_ascii=False),
        "note": note,
        "confirmed_text": confirmed_text,
        "speaker_intent": speaker_intent,
        "transcript_sha256": current_hash,
    }
    row = db.execute(
        """SELECT * FROM quality_reviews
           WHERE drive_id=? AND segment_id=? AND candidate_hash=? AND is_current=1""",
        (drive_id, segment_id, fingerprint),
    ).fetchone()
    if row is None:
        raise ValueError("Aktueller QA-Kandidat mit diesem Fingerabdruck fehlt")
    candidate_source_hash = row["candidate_transcript_sha256"]
    if candidate_source_hash is None:
        raise ValueError(
            "QA-Kandidat besitzt keinen Versionshash; Segmentdatei neu registrieren"
        )
    if candidate_source_hash != current_hash:
        raise ValueError(
            "Transkript wurde seit der Kandidatenregistrierung geändert; "
            "Segmentdatei neu registrieren"
        )
    if row["status"] != "PENDING":
        if all(row[key] == value for key, value in decision.items()):
            return False
        raise FileExistsError(
            "QA-Kandidat besitzt bereits eine abweichende menschliche Entscheidung"
        )
    moment = time.time() if now is None else now
    with db:
        cursor = db.execute(
            """UPDATE quality_reviews
               SET status=?, issue_types_json=?, note=?, confirmed_text=?,
                   speaker_intent=?, transcript_sha256=?, decided_at=?
               WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                 AND is_current=1 AND status='PENDING'""",
            (
                status,
                decision["issue_types_json"],
                note,
                confirmed_text,
                speaker_intent,
                current_hash,
                moment,
                drive_id,
                segment_id,
                fingerprint,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("QA-Entscheidung wurde gleichzeitig verändert")
    return True


def curate_quality_review(
    db: sqlite3.Connection,
    drive_id: str,
    segment_id: str,
    fingerprint: str,
    action: str,
    *,
    transcript_sha256: str,
    confirmed_text: str | None = None,
    now: float | None = None,
) -> bool:
    """Add immutable curation while preserving the hearing-decision evidence."""
    if action not in CURATION_ACTIONS:
        raise ValueError("Kuratierung muss REPLACE oder DELETE sein")
    if action == "REPLACE" and (
        not isinstance(confirmed_text, str) or not confirmed_text.strip()
    ):
        raise ValueError("REPLACE benötigt einen bestätigten Ersatztext")
    if action == "DELETE" and confirmed_text is not None:
        raise ValueError("DELETE darf keinen Ersatztext tragen")

    current_hash = _validate_transcript_sha256(transcript_sha256)
    row = db.execute(
        """SELECT * FROM quality_reviews
           WHERE drive_id=? AND segment_id=? AND candidate_hash=? AND is_current=1""",
        (drive_id, segment_id, fingerprint),
    ).fetchone()
    if row is None:
        raise ValueError("Aktueller QA-Kandidat mit diesem Fingerabdruck fehlt")
    if row["status"] != "CONFIRMED":
        raise ValueError("Nur bestätigte QA-Entscheidungen können kuratiert werden")
    if (
        row["candidate_transcript_sha256"] != current_hash
        or row["transcript_sha256"] != current_hash
    ):
        raise ValueError(
            "Transkriptversion stimmt nicht mit Kandidat und Entscheidung überein"
        )

    try:
        issue_values = json.loads(row["issue_types_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("QA-Entscheidung enthält ungültige Fehlerarten") from exc
    if (
        not isinstance(issue_values, list)
        or not issue_values
        or not all(
            isinstance(issue, str) and issue.strip() for issue in issue_values
        )
    ):
        raise ValueError("QA-Entscheidung enthält ungültige Fehlerarten")
    issues = set(issue_values)
    unknown = issues - ISSUE_TYPES
    if unknown:
        raise ValueError(
            "QA-Entscheidung enthält unbekannte Fehlerarten: "
            + ", ".join(sorted(unknown))
        )
    if not issues & TEXT_ISSUES:
        raise ValueError("Reiner Grenzfehler benötigt keine Textkuratierung")
    if action == "DELETE" and "HALLUCINATION" not in issues:
        raise ValueError("DELETE erfordert die Fehlerart HALLUCINATION")

    existing_action = row["curation_action"]
    existing_evidence = row["confirmed_text"]
    existing_replacement = row["curated_text"]
    if existing_action is not None:
        if existing_action == action and existing_replacement == confirmed_text:
            return False
        raise FileExistsError(
            "QA-Entscheidung besitzt bereits eine abweichende Kuratierung"
        )

    moment = time.time() if now is None else now
    with db:
        cursor = db.execute(
            """UPDATE quality_reviews
               SET curation_action=?, curated_text=?, curated_at=?
               WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                 AND is_current=1 AND status='CONFIRMED'
                 AND curation_action IS NULL
                 AND curated_text IS NULL
                 AND confirmed_text IS ?
                 AND candidate_transcript_sha256=? AND transcript_sha256=?""",
            (
                action,
                confirmed_text,
                moment,
                drive_id,
                segment_id,
                fingerprint,
                existing_evidence,
                current_hash,
                current_hash,
            ),
        )
        if cursor.rowcount != 1:
            concurrent = db.execute(
                """SELECT status, curation_action, confirmed_text, curated_text,
                          candidate_transcript_sha256, transcript_sha256
                   FROM quality_reviews
                   WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                     AND is_current=1""",
                (drive_id, segment_id, fingerprint),
            ).fetchone()
            if (
                concurrent is not None
                and concurrent["status"] == "CONFIRMED"
                and concurrent["curation_action"] == action
                and concurrent["curated_text"] == confirmed_text
                and concurrent["candidate_transcript_sha256"] == current_hash
                and concurrent["transcript_sha256"] == current_hash
            ):
                return False
            raise RuntimeError("QA-Kuratierung wurde gleichzeitig verändert")
    return True


def revise_quality_review_curation(
    db: sqlite3.Connection,
    drive_id: str,
    segment_id: str,
    fingerprint: str,
    action: str,
    *,
    transcript_sha256: str,
    note: str,
    confirmed_text: str | None = None,
    now: float | None = None,
) -> bool:
    """Supersede one curation while retaining an explicit audit event."""
    if action not in CURATION_ACTIONS:
        raise ValueError("Kuratierungsrevision muss REPLACE oder DELETE sein")
    if action == "REPLACE" and (
        not isinstance(confirmed_text, str) or not confirmed_text.strip()
    ):
        raise ValueError("REPLACE benötigt einen bestätigten Ersatztext")
    if action == "DELETE" and confirmed_text is not None:
        raise ValueError("DELETE darf keinen Ersatztext tragen")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("Kuratierungsrevision benötigt eine Begründung")

    current_hash = _validate_transcript_sha256(transcript_sha256)
    row = db.execute(
        """SELECT * FROM quality_reviews
           WHERE drive_id=? AND segment_id=? AND candidate_hash=? AND is_current=1""",
        (drive_id, segment_id, fingerprint),
    ).fetchone()
    if row is None:
        raise ValueError("Aktueller QA-Kandidat mit diesem Fingerabdruck fehlt")
    if row["status"] != "CONFIRMED":
        raise ValueError("Nur bestätigte QA-Entscheidungen können revidiert werden")
    if (
        row["candidate_transcript_sha256"] != current_hash
        or row["transcript_sha256"] != current_hash
    ):
        raise ValueError(
            "Transkriptversion stimmt nicht mit Kandidat und Entscheidung überein"
        )

    try:
        issue_values = json.loads(row["issue_types_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("QA-Entscheidung enthält ungültige Fehlerarten") from exc
    if (
        not isinstance(issue_values, list)
        or not issue_values
        or not all(
            isinstance(issue, str) and issue.strip() for issue in issue_values
        )
    ):
        raise ValueError("QA-Entscheidung enthält ungültige Fehlerarten")
    issues = set(issue_values)
    unknown = issues - ISSUE_TYPES
    if unknown:
        raise ValueError(
            "QA-Entscheidung enthält unbekannte Fehlerarten: "
            + ", ".join(sorted(unknown))
        )
    if not issues & TEXT_ISSUES:
        raise ValueError("Reiner Grenzfehler benötigt keine Textkuratierung")
    if action == "DELETE" and "HALLUCINATION" not in issues:
        raise ValueError("DELETE erfordert die Fehlerart HALLUCINATION")

    previous_action = row["curation_action"]
    previous_text = row["curated_text"]
    previous_at = row["curated_at"]
    if previous_action is None:
        raise ValueError("QA-Entscheidung besitzt noch keine Kuratierung")
    if previous_action == action and previous_text == confirmed_text:
        return False

    moment = time.time() if now is None else now
    with db:
        cursor = db.execute(
            """UPDATE quality_reviews
               SET curation_action=?, curated_text=?, curated_at=?
               WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                 AND is_current=1 AND status='CONFIRMED'
                 AND curation_action=? AND curated_text IS ? AND curated_at IS ?
                 AND candidate_transcript_sha256=? AND transcript_sha256=?""",
            (
                action,
                confirmed_text,
                moment,
                drive_id,
                segment_id,
                fingerprint,
                previous_action,
                previous_text,
                previous_at,
                current_hash,
                current_hash,
            ),
        )
        if cursor.rowcount != 1:
            concurrent = db.execute(
                """SELECT status, curation_action, curated_text,
                          candidate_transcript_sha256, transcript_sha256
                   FROM quality_reviews
                   WHERE drive_id=? AND segment_id=? AND candidate_hash=?
                     AND is_current=1""",
                (drive_id, segment_id, fingerprint),
            ).fetchone()
            if (
                concurrent is not None
                and concurrent["status"] == "CONFIRMED"
                and concurrent["curation_action"] == action
                and concurrent["curated_text"] == confirmed_text
                and concurrent["candidate_transcript_sha256"] == current_hash
                and concurrent["transcript_sha256"] == current_hash
            ):
                return False
            raise RuntimeError("QA-Kuratierungsrevision wurde gleichzeitig verändert")

        revision = db.execute(
            """SELECT COALESCE(MAX(revision), 0) + 1
               FROM quality_review_curation_revisions
               WHERE drive_id=? AND segment_id=? AND candidate_hash=?""",
            (drive_id, segment_id, fingerprint),
        ).fetchone()[0]
        db.execute(
            """INSERT INTO quality_review_curation_revisions
               (drive_id, segment_id, candidate_hash, revision,
                previous_action, previous_text, action, curated_text,
                transcript_sha256, note, revised_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                drive_id,
                segment_id,
                fingerprint,
                revision,
                previous_action,
                previous_text,
                action,
                confirmed_text,
                current_hash,
                note.strip(),
                moment,
            ),
        )
    return True


def open_readonly_state(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValueError(f"Pipeline-Datenbank fehlt: {path}")
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _serializable(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["flags"] = json.loads(result.pop("flags_json"))
    result["issue_types"] = json.loads(result.pop("issue_types_json"))
    result["is_current"] = bool(result["is_current"])
    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Persistente Qualitätsprüfungen anzeigen oder ausdrücklich entscheiden."
    )
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    registration = parser.add_mutually_exclusive_group()
    registration.add_argument(
        "--register-segments", type=Path, action="append", default=[],
        metavar="SEGMENTE_JSON",
        help="Auffälligkeiten aus einer validierten Segmentdatei registrieren",
    )
    registration.add_argument(
        "--register-manual", type=Path, metavar="SEGMENTE_JSON",
        help="Ein mit --segment-id gewähltes Segment manuell registrieren",
    )
    parser.add_argument("--drive-id")
    parser.add_argument("--segment-id")
    parser.add_argument("--candidate-hash")
    parser.add_argument("--status", choices=sorted(REVIEW_STATUSES))
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--confirm", action="store_true")
    operation.add_argument("--dismiss", action="store_true")
    operation.add_argument("--curate-replacement", metavar="TEXT")
    operation.add_argument("--curate-delete", action="store_true")
    operation.add_argument("--revise-replacement", metavar="TEXT")
    operation.add_argument("--revise-delete", action="store_true")
    parser.add_argument("--issue", action="append", default=[], choices=sorted(ISSUE_TYPES))
    parser.add_argument("--note")
    parser.add_argument("--confirmed-text")
    parser.add_argument("--speaker-intent")
    parser.add_argument("--revision-note")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def _validate_operation(args: argparse.Namespace) -> None:
    deciding = args.confirm or args.dismiss
    curating = args.curate_replacement is not None or args.curate_delete
    revising = args.revise_replacement is not None or args.revise_delete
    registering_manual = args.register_manual is not None
    if (deciding or curating or revising) and not all(
        (args.drive_id, args.segment_id, args.candidate_hash)
    ):
        raise ValueError(
            "Entscheiden und Kuratieren erfordern --drive-id, --segment-id "
            "und --candidate-hash"
        )
    decision_details_supplied = bool(args.issue) or any(
        value is not None
        for value in (args.note, args.confirmed_text, args.speaker_intent)
    )
    if not deciding and decision_details_supplied:
        raise ValueError("Entscheidungsdetails erfordern --confirm oder --dismiss")
    if revising and (
        not isinstance(args.revision_note, str) or not args.revision_note.strip()
    ):
        raise ValueError("Kuratierungsrevision erfordert --revision-note")
    if not revising and args.revision_note is not None:
        raise ValueError("--revision-note erfordert eine Kuratierungsrevision")
    if (args.register_segments or registering_manual) and (
        deciding or curating or revising
    ):
        raise ValueError(
            "Registrieren, Entscheiden und Kuratieren sind getrennte Schritte"
        )
    if args.register_segments and any(
        (args.drive_id, args.segment_id, args.candidate_hash, args.status)
    ):
        raise ValueError("Registrieren darf nicht mit Anzeigefiltern kombiniert werden")
    if registering_manual:
        if args.segment_id is None:
            raise ValueError("--register-manual erfordert --segment-id")
        if any((args.drive_id, args.candidate_hash, args.status)):
            raise ValueError(
                "Manuelles Registrieren darf nicht mit Anzeigefiltern "
                "kombiniert werden"
            )
    if not (deciding or curating or revising) and args.candidate_hash is not None:
        raise ValueError(
            "--candidate-hash wird nur für eine Entscheidung oder Kuratierung verwendet"
        )
    if (deciding or curating or revising) and args.status is not None:
        raise ValueError("--status ist ein Anzeigefilter, keine Schreiboperation")


def _print_rows(rows: list[sqlite3.Row], as_json: bool) -> None:
    items = [_serializable(row) for row in rows]
    if as_json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    if not items:
        print("Keine aktuellen QA-Kandidaten.")
        return
    for item in items:
        issues = ",".join(item["issue_types"]) or "-"
        print(
            f"{item['status']} id={item['drive_id']} segment={item['segment_id']} "
            f"hash={item['candidate_hash']} issues={issues}"
        )
        print(f"  {item['segment_start']:.3f}–{item['segment_end']:.3f}s {item['segment_text']}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        _validate_operation(args)
        deciding = args.confirm or args.dismiss
        curating = args.curate_replacement is not None or args.curate_delete
        revising = args.revise_replacement is not None or args.revise_delete
        if (
            args.register_segments
            or args.register_manual
            or deciding
            or curating
            or revising
        ):
            with open_state(args.state) as db:
                ensure_quality_state(db)
                if args.register_segments:
                    for path in args.register_segments:
                        payload = load_segment_metadata(path)
                        source_id = payload.get("source_id")
                        if not isinstance(source_id, str) or not source_id.strip():
                            raise ValueError(f"Segmentdatei enthält keine Drive-ID: {path}")
                        transcript_sha256 = transcript_sha256_for_drive(db, source_id)
                        rows = sync_quality_candidates(
                            db,
                            source_id,
                            find_suspicious_segments(payload),
                            transcript_sha256=transcript_sha256,
                            segment_transcript_sha256=payload.get(
                                "transcript_sha256"
                            ),
                        )
                        print(f"Registriert id={source_id}: {len(rows)} aktuelle Kandidaten")
                elif args.register_manual:
                    payload = load_segment_metadata(args.register_manual)
                    source_id = payload.get("source_id")
                    if not isinstance(source_id, str) or not source_id.strip():
                        raise ValueError(
                            "Segmentdatei enthält keine Drive-ID: "
                            f"{args.register_manual}"
                        )
                    transcript_sha256 = transcript_sha256_for_drive(db, source_id)
                    candidate = manual_candidate_from_payload(
                        payload, args.segment_id
                    )
                    row, changed = register_manual_quality_candidate(
                        db,
                        source_id,
                        candidate,
                        transcript_sha256=transcript_sha256,
                        segment_transcript_sha256=payload.get(
                            "transcript_sha256"
                        ),
                    )
                    state = "registriert" if changed else "bereits aktuell"
                    print(
                        f"Manueller QA-Kandidat {state}: id={source_id} "
                        f"segment={row['segment_id']} "
                        f"hash={row['candidate_hash']}"
                    )
                elif deciding:
                    transcript_sha256 = transcript_sha256_for_drive(
                        db, args.drive_id
                    )
                    changed = decide_quality_review(
                        db,
                        args.drive_id,
                        args.segment_id,
                        args.candidate_hash,
                        "CONFIRMED" if args.confirm else "DISMISSED",
                        transcript_sha256=transcript_sha256,
                        issue_types=args.issue,
                        note=args.note,
                        confirmed_text=args.confirmed_text,
                        speaker_intent=args.speaker_intent,
                    )
                    print("QA-Entscheidung gespeichert." if changed else "QA-Entscheidung bereits identisch vorhanden.")
                elif curating:
                    transcript_sha256 = transcript_sha256_for_drive(
                        db, args.drive_id
                    )
                    changed = curate_quality_review(
                        db,
                        args.drive_id,
                        args.segment_id,
                        args.candidate_hash,
                        "DELETE" if args.curate_delete else "REPLACE",
                        transcript_sha256=transcript_sha256,
                        confirmed_text=args.curate_replacement,
                    )
                    print(
                        "QA-Kuratierung gespeichert."
                        if changed
                        else "QA-Kuratierung bereits identisch vorhanden."
                    )
                else:
                    transcript_sha256 = transcript_sha256_for_drive(
                        db, args.drive_id
                    )
                    changed = revise_quality_review_curation(
                        db,
                        args.drive_id,
                        args.segment_id,
                        args.candidate_hash,
                        "DELETE" if args.revise_delete else "REPLACE",
                        transcript_sha256=transcript_sha256,
                        confirmed_text=args.revise_replacement,
                        note=args.revision_note,
                    )
                    print(
                        "QA-Kuratierungsrevision gespeichert."
                        if changed
                        else "QA-Kuratierungsrevision bereits identisch vorhanden."
                    )
            return 0

        with open_readonly_state(args.state) as db:
            rows = current_quality_reviews(
                db, status=args.status, drive_id=args.drive_id
            )
            if args.segment_id is not None:
                rows = [row for row in rows if row["segment_id"] == args.segment_id]
            _print_rows(rows, args.json)
        return 0
    except (FileExistsError, OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        print(f"[X] QA-Status fehlgeschlagen: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
