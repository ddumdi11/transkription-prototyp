import json
import tempfile
import unittest
from pathlib import Path

from inbox_watcher import open_state
from quality_reviews import (
    _validate_operation,
    candidate_hash,
    current_quality_reviews,
    curate_quality_review,
    decide_quality_review,
    ensure_quality_state,
    manual_candidate_from_payload,
    parse_args,
    register_manual_quality_candidate,
    revise_quality_review_curation,
    sync_quality_candidates,
)


TRANSCRIPT_SHA256 = "a" * 64
CHANGED_TRANSCRIPT_SHA256 = "b" * 64


def candidate(text="Sehr viel Text in einem viel zu kurzen Segment."):
    return {
        "id": "segment-000001",
        "start": 10.0,
        "end": 10.5,
        "duration": 0.5,
        "text_characters": len(text),
        "chars_per_second": len(text) / 0.5,
        "raw_text": f" {text} ",
        "text": text,
        "flags": ["implausible_text_density"],
        "explicitly_selected": False,
        "previous_gap": 0.0,
        "next_gap": 30.0,
    }


def segment_payload(*segments, transcript_sha256=TRANSCRIPT_SHA256):
    """Build minimal validated segment metadata for registration tests."""
    return {
        "schema_version": 1,
        "source_id": "drive-id",
        "transcript_sha256": transcript_sha256,
        "segments": list(segments),
    }


class QualityReviewsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = open_state(Path(self.temp.name) / "state.sqlite3")
        ensure_quality_state(self.db)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_sync_registers_pending_candidate_idempotently(self):
        item = candidate()
        first = sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        second = sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1100,
        )

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        row = second[0]
        self.assertEqual(row["status"], "PENDING")
        self.assertEqual(
            row["candidate_hash"], candidate_hash(item, TRANSCRIPT_SHA256)
        )
        self.assertEqual(
            row["candidate_transcript_sha256"], TRANSCRIPT_SHA256
        )
        self.assertEqual(row["first_detected_at"], 1000)
        self.assertEqual(row["last_detected_at"], 1100)
        count = self.db.execute("SELECT COUNT(*) FROM quality_reviews").fetchone()[0]
        self.assertEqual(count, 1)

    def test_changed_candidate_supersedes_without_destroying_decision(self):
        original = candidate()
        fingerprint = candidate_hash(original, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [original],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db,
            "drive-id",
            "segment-000001",
            fingerprint,
            "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["BOUNDARY_ERROR"],
            now=1010,
        )

        changed = candidate("Ein anderer Segmenttext mit ebenfalls hoher Textdichte.")
        rows = sync_quality_candidates(
            self.db, "drive-id", [changed],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1100,
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "PENDING")
        self.assertNotEqual(rows[0]["candidate_hash"], fingerprint)
        history = list(self.db.execute(
            "SELECT status, is_current FROM quality_reviews ORDER BY first_detected_at"
        ))
        self.assertEqual(
            [(row["status"], row["is_current"]) for row in history],
            [("CONFIRMED", 0), ("PENDING", 1)],
        )

    def test_manual_candidate_coexists_with_automatic_rescan(self):
        """Keep same-version manual findings beside automatic detector rows."""
        automatic = candidate()
        sync_quality_candidates(
            self.db, "drive-id", [automatic],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        selected = {
            "id": "segment-000002",
            "start": 20.0,
            "end": 25.0,
            "raw_text": " Normal gesprochener Text. ",
            "text": "Normal gesprochener Text.",
        }
        manual = manual_candidate_from_payload(
            segment_payload(selected), "segment-000002"
        )

        row, changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1010,
        )
        repeated, repeated_changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1020,
        )
        rescanned = sync_quality_candidates(
            self.db, "drive-id", [automatic],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1100,
        )

        self.assertTrue(changed)
        self.assertFalse(repeated_changed)
        self.assertEqual(row["candidate_origin"], "MANUAL")
        self.assertEqual(repeated["candidate_hash"], row["candidate_hash"])
        self.assertEqual(len(rescanned), 1)
        current = current_quality_reviews(self.db)
        self.assertEqual(len(current), 2)
        self.assertEqual(
            {item["candidate_origin"] for item in current},
            {"AUTOMATIC", "MANUAL"},
        )
        self.assertIn(
            "manual_selection", json.loads(row["flags_json"])
        )

    def test_automatic_sync_rejects_changed_manual_segment_material(self):
        """Reject changed same-version detector material for a manual row."""
        manual = candidate()
        manual["flags"] = sorted(
            set(manual["flags"]) | {"manual_selection"}
        )
        register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1000,
        )

        for field, value in (
            ("text", "Abweichender Segmenttext."),
            ("end", 11.0),
        ):
            with self.subTest(field=field):
                changed = candidate()
                changed[field] = value
                with self.assertRaisesRegex(ValueError, "Segmentmaterial"):
                    sync_quality_candidates(
                        self.db,
                        "drive-id",
                        [changed],
                        transcript_sha256=TRANSCRIPT_SHA256,
                        segment_transcript_sha256=TRANSCRIPT_SHA256,
                        now=1100,
                    )

        current = current_quality_reviews(self.db)
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["candidate_origin"], "MANUAL")
        self.assertEqual(current[0]["segment_text"], manual["text"])

    def test_manual_registration_reuses_current_automatic_candidate(self):
        """Promote matching automatic evidence to a durable manual finding."""
        automatic = candidate()
        registered = sync_quality_candidates(
            self.db, "drive-id", [automatic],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )[0]
        manual = dict(automatic)
        manual["flags"] = sorted(
            set(manual["flags"]) | {"manual_selection"}
        )

        row, changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1100,
        )

        self.assertTrue(changed)
        self.assertEqual(row["candidate_hash"], registered["candidate_hash"])
        self.assertEqual(row["candidate_origin"], "MANUAL")
        rescanned = sync_quality_candidates(
            self.db,
            "drive-id",
            [],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1200,
        )
        self.assertEqual(rescanned, [])
        self.assertEqual(
            current_quality_reviews(self.db)[0]["candidate_origin"],
            "MANUAL",
        )
        count = self.db.execute(
            "SELECT COUNT(*) FROM quality_reviews"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_automatic_sync_deactivates_manual_candidate_from_old_version(self):
        """Retire a manual finding when an automatic scan sees a new version."""
        selected = {
            "id": "segment-000002",
            "start": 20.0,
            "end": 25.0,
            "raw_text": " Normal gesprochener Text. ",
            "text": "Normal gesprochener Text.",
        }
        manual = manual_candidate_from_payload(
            segment_payload(selected), "segment-000002"
        )
        row, changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1000,
        )

        automatic = sync_quality_candidates(
            self.db,
            "drive-id",
            [],
            transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            segment_transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            now=1100,
        )

        self.assertTrue(changed)
        self.assertEqual(automatic, [])
        self.assertEqual(current_quality_reviews(self.db), [])
        historical = self.db.execute(
            "SELECT is_current FROM quality_reviews WHERE candidate_hash=?",
            (row["candidate_hash"],),
        ).fetchone()
        self.assertEqual(historical["is_current"], 0)

    def test_manual_registration_rejects_stale_segment_metadata(self):
        """Reject sidecar metadata that does not match the live transcript."""
        selected = {
            "id": "segment-000002",
            "start": 20.0,
            "end": 25.0,
            "raw_text": " Normal gesprochener Text. ",
            "text": "Normal gesprochener Text.",
        }
        manual = manual_candidate_from_payload(
            segment_payload(selected), "segment-000002"
        )

        with self.assertRaisesRegex(
            ValueError, "nicht zur aktuellen Transkriptversion"
        ):
            register_manual_quality_candidate(
                self.db,
                "drive-id",
                manual,
                transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
                segment_transcript_sha256=TRANSCRIPT_SHA256,
                now=1000,
            )

        self.assertEqual(current_quality_reviews(self.db), [])

    def test_manual_selection_ignores_other_suspicious_segments(self):
        """Select exactly the requested segment from a multi-candidate file."""
        unrelated = candidate()
        selected = {
            "id": "segment-000002",
            "start": 20.0,
            "end": 25.0,
            "raw_text": " Normal gesprochener Text. ",
            "text": "Normal gesprochener Text.",
        }

        manual = manual_candidate_from_payload(
            segment_payload(unrelated, selected), "segment-000002"
        )

        self.assertEqual(manual["id"], "segment-000002")
        self.assertIn("manual_selection", manual["flags"])

    def test_manual_registration_rejects_changed_segment_material(self):
        """Do not reuse a same-version row for changed text or boundaries."""
        automatic = candidate()
        sync_quality_candidates(
            self.db,
            "drive-id",
            [automatic],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1000,
        )
        for field, value in (
            ("text", "Abweichender Segmenttext."),
            ("start", 9.5),
        ):
            with self.subTest(field=field):
                changed = dict(automatic)
                changed[field] = value
                changed["flags"] = sorted(
                    set(changed["flags"]) | {"manual_selection"}
                )

                with self.assertRaisesRegex(ValueError, "Segmentmaterial"):
                    register_manual_quality_candidate(
                        self.db,
                        "drive-id",
                        changed,
                        transcript_sha256=TRANSCRIPT_SHA256,
                        segment_transcript_sha256=TRANSCRIPT_SHA256,
                        now=1100,
                    )

        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["candidate_origin"], "AUTOMATIC")
        self.assertEqual(row["segment_text"], automatic["text"])

    def test_manual_registration_reactivates_matching_history(self):
        """Reuse a matching historical manual row with its decision intact."""
        selected = {
            "id": "segment-000002",
            "start": 20.0,
            "end": 25.0,
            "raw_text": " Normal gesprochener Text. ",
            "text": "Normal gesprochener Text.",
        }
        manual = manual_candidate_from_payload(
            segment_payload(selected), "segment-000002"
        )
        original, _ = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1000,
        )
        decide_quality_review(
            self.db,
            "drive-id",
            original["segment_id"],
            original["candidate_hash"],
            "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"],
            confirmed_text="Bestätigter Text.",
            now=1010,
        )
        self.db.execute(
            "UPDATE quality_reviews SET is_current=0 WHERE candidate_hash=?",
            (original["candidate_hash"],),
        )
        self.db.commit()

        restored, changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1100,
        )

        self.assertTrue(changed)
        self.assertEqual(restored["candidate_hash"], original["candidate_hash"])
        self.assertEqual(restored["status"], "CONFIRMED")
        self.assertEqual(restored["confirmed_text"], "Bestätigter Text.")
        count = self.db.execute(
            "SELECT COUNT(*) FROM quality_reviews"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_manual_registration_retires_current_old_version(self):
        """Preserve old history and register the selected new transcript version."""
        selected = {
            "id": "segment-000002",
            "start": 20.0,
            "end": 25.0,
            "raw_text": " Normal gesprochener Text. ",
            "text": "Normal gesprochener Text.",
        }
        manual = manual_candidate_from_payload(
            segment_payload(selected), "segment-000002"
        )
        old, _ = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1000,
        )

        current, changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            segment_transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            now=1100,
        )

        self.assertTrue(changed)
        self.assertNotEqual(current["candidate_hash"], old["candidate_hash"])
        self.assertEqual(
            current["candidate_transcript_sha256"],
            CHANGED_TRANSCRIPT_SHA256,
        )
        history = list(self.db.execute(
            """SELECT candidate_hash, is_current FROM quality_reviews
               ORDER BY first_detected_at"""
        ))
        self.assertEqual(
            [(row["candidate_hash"], row["is_current"]) for row in history],
            [(old["candidate_hash"], 0), (current["candidate_hash"], 1)],
        )

    def test_manual_registration_retires_all_old_rows_for_drive(self):
        """Retire every current old-version row for the recording."""
        first = candidate()
        second = candidate("Ein zweiter auffälliger Segmenttext.")
        second.update({
            "id": "segment-000002",
            "start": 20.0,
            "end": 20.5,
        })
        sync_quality_candidates(
            self.db,
            "drive-id",
            [first, second],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256,
            now=1000,
        )
        self.db.execute(
            """UPDATE quality_reviews SET candidate_transcript_sha256=NULL
               WHERE drive_id='drive-id' AND segment_id='segment-000002'"""
        )
        self.db.commit()
        selected = {
            "id": "segment-000003",
            "start": 30.0,
            "end": 35.0,
            "raw_text": " Neuer normaler Segmenttext. ",
            "text": "Neuer normaler Segmenttext.",
        }
        manual = manual_candidate_from_payload(
            segment_payload(
                selected,
                transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            ),
            "segment-000003",
        )

        current, changed = register_manual_quality_candidate(
            self.db,
            "drive-id",
            manual,
            transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            segment_transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            now=1100,
        )

        self.assertTrue(changed)
        self.assertEqual(current["segment_id"], "segment-000003")
        current_rows = current_quality_reviews(self.db)
        self.assertEqual(
            [row["segment_id"] for row in current_rows],
            ["segment-000003"],
        )
        old_rows = list(self.db.execute(
            """SELECT segment_id, is_current, candidate_transcript_sha256
               FROM quality_reviews
               WHERE drive_id='drive-id' AND segment_id IN (
                   'segment-000001', 'segment-000002'
               )
               ORDER BY segment_id"""
        ))
        self.assertEqual(
            [
                (
                    row["segment_id"],
                    row["is_current"],
                    row["candidate_transcript_sha256"],
                )
                for row in old_rows
            ],
            [
                ("segment-000001", 0, TRANSCRIPT_SHA256),
                ("segment-000002", 0, None),
            ],
        )

    def test_confirmation_is_exact_and_idempotent(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )

        changed = decide_quality_review(
            self.db,
            "drive-id",
            "segment-000001",
            fingerprint,
            "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["WORD_ERROR", "BOUNDARY_ERROR"],
            note="Text vorhanden, Zeitgrenze falsch.",
            confirmed_text="Bestätigter Text",
            speaker_intent="Gemeinte Präzisierung",
            now=1100,
        )
        repeated = decide_quality_review(
            self.db,
            "drive-id",
            "segment-000001",
            fingerprint,
            "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["BOUNDARY_ERROR", "WORD_ERROR"],
            note="Text vorhanden, Zeitgrenze falsch.",
            confirmed_text="Bestätigter Text",
            speaker_intent="Gemeinte Präzisierung",
            now=1200,
        )

        self.assertTrue(changed)
        self.assertFalse(repeated)
        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["status"], "CONFIRMED")
        self.assertEqual(
            json.loads(row["issue_types_json"]),
            ["BOUNDARY_ERROR", "WORD_ERROR"],
        )
        self.assertEqual(row["decided_at"], 1100)
        self.assertEqual(row["transcript_sha256"], TRANSCRIPT_SHA256)

    def test_divergent_second_decision_is_rejected(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db,
            "drive-id",
            "segment-000001",
            fingerprint,
            "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["BOUNDARY_ERROR"],
            now=1100,
        )

        with self.assertRaisesRegex(FileExistsError, "abweichende"):
            decide_quality_review(
                self.db,
                "drive-id",
                "segment-000001",
                fingerprint,
                "CONFIRMED",
                transcript_sha256=TRANSCRIPT_SHA256,
                issue_types=["OMISSION"],
                now=1200,
            )

    def test_confirmed_review_can_be_curated_exactly_once(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )

        changed = curate_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Vollständiger bestätigter Text.", now=1200,
        )
        repeated = curate_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Vollständiger bestätigter Text.", now=1300,
        )

        self.assertTrue(changed)
        self.assertFalse(repeated)
        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["curation_action"], "REPLACE")
        self.assertIsNone(row["confirmed_text"])
        self.assertEqual(row["curated_text"], "Vollständiger bestätigter Text.")
        self.assertEqual(row["curated_at"], 1200)

        with self.assertRaisesRegex(FileExistsError, "abweichende Kuratierung"):
            curate_quality_review(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Anderer Text.", now=1400,
            )

    def test_replacement_is_separate_from_hearing_evidence(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"],
            confirmed_text="Längerer Belegtext aus dem Hörfenster.",
            now=1100,
        )

        changed = curate_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Präziser Ersatz nur für dieses Segment.",
            now=1200,
        )

        self.assertTrue(changed)
        row = current_quality_reviews(self.db)[0]
        self.assertEqual(
            row["confirmed_text"], "Längerer Belegtext aus dem Hörfenster."
        )
        self.assertEqual(
            row["curated_text"], "Präziser Ersatz nur für dieses Segment."
        )

    def test_curation_revision_preserves_audit_event(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )
        curate_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Zu weit greifender Ersatz.", now=1200,
        )

        changed = revise_quality_review_curation(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Neu zugeschnittener Ersatz.",
            note="Überlappung mit dem Folgesegment entfernt.", now=1300,
        )
        repeated = revise_quality_review_curation(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Neu zugeschnittener Ersatz.",
            note="Identische Wiederholung.", now=1400,
        )

        self.assertTrue(changed)
        self.assertFalse(repeated)
        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["curated_text"], "Neu zugeschnittener Ersatz.")
        self.assertEqual(row["curated_at"], 1300)
        revision = self.db.execute(
            "SELECT * FROM quality_review_curation_revisions"
        ).fetchone()
        self.assertEqual(revision["revision"], 1)
        self.assertEqual(revision["previous_action"], "REPLACE")
        self.assertEqual(revision["previous_text"], "Zu weit greifender Ersatz.")
        self.assertEqual(revision["action"], "REPLACE")
        self.assertEqual(revision["curated_text"], "Neu zugeschnittener Ersatz.")
        self.assertEqual(
            revision["note"], "Überlappung mit dem Folgesegment entfernt."
        )

    def test_curation_revision_requires_existing_curation_and_reason(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )

        with self.assertRaisesRegex(ValueError, "noch keine Kuratierung"):
            revise_quality_review_curation(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Ersatz.", note="Erster Versuch.", now=1200,
            )
        with self.assertRaisesRegex(ValueError, "Begründung"):
            revise_quality_review_curation(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Ersatz.", note="", now=1200,
            )

    def test_schema_migration_preserves_legacy_replacement(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )
        curate_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Alter gemeinsam gespeicherter Ersatz.", now=1200,
        )
        self.db.execute(
            "UPDATE quality_reviews SET confirmed_text=curated_text"
        )
        columns = [
            str(row[1])
            for row in self.db.execute("PRAGMA table_info(quality_reviews)")
            if str(row[1]) not in {"candidate_origin", "curated_text"}
        ]
        joined = ", ".join(columns)
        self.db.execute(
            f"CREATE TABLE legacy_quality_reviews AS "
            f"SELECT {joined} FROM quality_reviews"
        )
        self.db.execute("DROP TABLE quality_reviews")
        self.db.execute(
            "ALTER TABLE legacy_quality_reviews RENAME TO quality_reviews"
        )
        self.db.commit()

        ensure_quality_state(self.db)

        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["candidate_origin"], "AUTOMATIC")
        self.assertEqual(row["confirmed_text"], "Alter gemeinsam gespeicherter Ersatz.")
        self.assertEqual(row["curated_text"], "Alter gemeinsam gespeicherter Ersatz.")

    def test_concurrent_identical_curation_is_idempotent(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )

        class RacingConnection:
            def __init__(self, inner):
                self.inner = inner
                self.injected = False

            def execute(self, sql, parameters=()):
                if (
                    not self.injected
                    and "SET curation_action=?" in sql
                ):
                    self.injected = True
                    self.inner.execute(
                        """UPDATE quality_reviews
                           SET curation_action='REPLACE',
                               curated_text='Vollständiger bestätigter Text.',
                               curated_at=1150
                           WHERE drive_id='drive-id'
                             AND segment_id='segment-000001'"""
                    )
                return self.inner.execute(sql, parameters)

            def __enter__(self):
                self.inner.__enter__()
                return self

            def __exit__(self, *args):
                return self.inner.__exit__(*args)

        changed = curate_quality_review(
            RacingConnection(self.db),
            "drive-id",
            "segment-000001",
            fingerprint,
            "REPLACE",
            transcript_sha256=TRANSCRIPT_SHA256,
            confirmed_text="Vollständiger bestätigter Text.",
            now=1200,
        )

        self.assertFalse(changed)
        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["curation_action"], "REPLACE")
        self.assertEqual(row["curated_text"], "Vollständiger bestätigter Text.")
        self.assertEqual(row["curated_at"], 1150)

    def test_delete_curation_requires_confirmed_hallucination(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["WORD_ERROR"], now=1100,
        )

        with self.assertRaisesRegex(ValueError, "HALLUCINATION"):
            curate_quality_review(
                self.db, "drive-id", "segment-000001", fingerprint, "DELETE",
                transcript_sha256=TRANSCRIPT_SHA256,
            )

        self.db.execute(
            "UPDATE quality_reviews SET issue_types_json='[\"HALLUCINATION\"]'"
        )
        self.db.commit()
        self.assertTrue(curate_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "DELETE",
            transcript_sha256=TRANSCRIPT_SHA256, now=1200,
        ))

    def test_curation_rejects_changed_transcript_version(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )

        with self.assertRaisesRegex(ValueError, "Transkriptversion"):
            curate_quality_review(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
                confirmed_text="Korrektur.",
            )

    def test_curation_rejects_pending_and_boundary_only_review(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )

        with self.assertRaisesRegex(ValueError, "Nur bestätigte"):
            curate_quality_review(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Korrektur.",
            )

        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["BOUNDARY_ERROR"], now=1100,
        )
        with self.assertRaisesRegex(ValueError, "Grenzfehler"):
            curate_quality_review(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Korrektur.",
            )

    def test_curation_rejects_malformed_issue_types(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        decide_quality_review(
            self.db, "drive-id", "segment-000001", fingerprint, "CONFIRMED",
            transcript_sha256=TRANSCRIPT_SHA256,
            issue_types=["OMISSION"], now=1100,
        )
        self.db.execute(
            "UPDATE quality_reviews SET issue_types_json='{\"OMISSION\": true}'"
        )
        self.db.commit()

        with self.assertRaisesRegex(ValueError, "ungültige Fehlerarten"):
            curate_quality_review(
                self.db, "drive-id", "segment-000001", fingerprint, "REPLACE",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Korrektur.",
            )

    def test_decision_rejects_transcript_changed_since_registration(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )

        with self.assertRaisesRegex(ValueError, "seit der Kandidatenregistrierung"):
            decide_quality_review(
                self.db,
                "drive-id",
                "segment-000001",
                fingerprint,
                "CONFIRMED",
                transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
                issue_types=["BOUNDARY_ERROR"],
                now=1100,
            )

        row = current_quality_reviews(self.db)[0]
        self.assertEqual(row["status"], "PENDING")
        self.assertIsNone(row["transcript_sha256"])

        replacement = sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
            segment_transcript_sha256=CHANGED_TRANSCRIPT_SHA256, now=1200,
        )[0]
        self.assertNotEqual(replacement["candidate_hash"], fingerprint)
        self.assertEqual(
            replacement["candidate_transcript_sha256"],
            CHANGED_TRANSCRIPT_SHA256,
        )

    def test_registration_rejects_stale_segment_metadata(self):
        with self.assertRaisesRegex(
            ValueError, "nicht zur aktuellen Transkriptversion"
        ):
            sync_quality_candidates(
                self.db,
                "drive-id",
                [candidate()],
                transcript_sha256=CHANGED_TRANSCRIPT_SHA256,
                segment_transcript_sha256=TRANSCRIPT_SHA256,
                now=1000,
            )

        count = self.db.execute(
            "SELECT COUNT(*) FROM quality_reviews"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_dismissal_rejects_issue_types(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )

        with self.assertRaisesRegex(ValueError, "keine Fehlerart"):
            decide_quality_review(
                self.db,
                "drive-id",
                "segment-000001",
                fingerprint,
                "DISMISSED",
                transcript_sha256=TRANSCRIPT_SHA256,
                issue_types=["BOUNDARY_ERROR"],
            )

        with self.assertRaisesRegex(ValueError, "keinen bestätigten Text"):
            decide_quality_review(
                self.db,
                "drive-id",
                "segment-000001",
                fingerprint,
                "DISMISSED",
                transcript_sha256=TRANSCRIPT_SHA256,
                confirmed_text="Kein Fehler",
            )

    def test_decision_rejects_invalid_transcript_hash(self):
        item = candidate()
        fingerprint = candidate_hash(item, TRANSCRIPT_SHA256)
        sync_quality_candidates(
            self.db, "drive-id", [item],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )

        with self.assertRaisesRegex(ValueError, "SHA-256"):
            decide_quality_review(
                self.db,
                "drive-id",
                "segment-000001",
                fingerprint,
                "CONFIRMED",
                transcript_sha256="not-a-hash",
                issue_types=["BOUNDARY_ERROR"],
            )

    def test_empty_rescan_removes_candidate_from_current_view(self):
        sync_quality_candidates(
            self.db, "drive-id", [candidate()],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1000,
        )
        sync_quality_candidates(
            self.db, "drive-id", [],
            transcript_sha256=TRANSCRIPT_SHA256,
            segment_transcript_sha256=TRANSCRIPT_SHA256, now=1100,
        )

        self.assertEqual(current_quality_reviews(self.db), [])
        row = self.db.execute("SELECT is_current FROM quality_reviews").fetchone()
        self.assertEqual(row["is_current"], 0)

    def test_empty_decision_details_are_rejected_outside_decision_mode(self):
        for option in ("--note", "--confirmed-text", "--speaker-intent"):
            with self.subTest(option=option):
                args = parse_args([option, ""])
                with self.assertRaisesRegex(ValueError, "Entscheidungsdetails"):
                    _validate_operation(args)

    def test_manual_registration_requires_segment_id(self):
        """Require an explicit segment selection for manual registration."""
        args = parse_args(["--register-manual", "segments.json"])
        with self.assertRaisesRegex(ValueError, "erfordert --segment-id"):
            _validate_operation(args)

    def test_manual_registration_rejects_display_filters(self):
        """Keep manual registration separate from read-only list filters."""
        args = parse_args([
            "--register-manual", "segments.json",
            "--segment-id", "segment-000001",
            "--status", "PENDING",
        ])
        with self.assertRaisesRegex(ValueError, "Anzeigefiltern"):
            _validate_operation(args)

    def test_curation_revision_requires_revision_note(self):
        args = parse_args([
            "--drive-id", "drive-id",
            "--segment-id", "segment-000001",
            "--candidate-hash", "candidate-hash",
            "--revise-replacement", "Neuer Ersatz.",
        ])
        with self.assertRaisesRegex(ValueError, "--revision-note"):
            _validate_operation(args)


if __name__ == "__main__":
    unittest.main()
