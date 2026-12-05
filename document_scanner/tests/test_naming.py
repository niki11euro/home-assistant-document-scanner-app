"""Synthetic metadata only; no document, scanner, or cloud access."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend
from naming import (AI_NAMING_INSTRUCTIONS, MAX_AI_FILENAME_BYTES, MAX_AI_FILENAME_CHARS,
                    filename_with_suffix, metadata_filename)


class NamingTests(unittest.TestCase):
    def bounded(self, filename):
        self.assertTrue(filename.endswith(".pdf"))
        self.assertLessEqual(len(filename), MAX_AI_FILENAME_CHARS)
        self.assertLessEqual(len(filename.encode("utf-8")), MAX_AI_FILENAME_BYTES)
        self.assertEqual(backend.normalize_filename(filename), filename)

    def test_precise_trade_registration_types_are_preserved(self):
        for kind in ("Gewerbeanmeldung", "Gewerbeummeldung", "Gewerbeabmeldung"):
            with self.subTest(kind=kind):
                result = metadata_filename({"date": "2026-12-05", "type": kind,
                                            "sender": "Zorneding", "subject": ""})
                self.assertEqual(result, f"2026-12-05_{kind}_Zorneding.pdf")
                self.bounded(result)

    def test_subject_adds_a_specific_reason_without_repeating_the_type(self):
        self.assertEqual(metadata_filename({"date": "2026-12-05", "type": "Gewerbeummeldung",
                                           "sender": "Zorneding", "subject": "Gewerbeummeldung Standortwechsel"}),
                         "2026-12-05_Gewerbeummeldung_Zorneding_Standortwechsel.pdf")

    def test_unknown_fields_are_omitted(self):
        for unknown in ("", "unbekannt", "unknown", "keine Angabe", None, 123):
            with self.subTest(unknown=unknown):
                result = metadata_filename({"date": unknown, "type": "Rechnung", "sender": unknown,
                                            "subject": unknown})
                self.assertEqual(result, "Rechnung.pdf")

    def test_all_unknown_metadata_is_not_a_usable_ai_name(self):
        for data in ({}, {"date": "2026-12-05"}, {"type": "unbekannt"}, None, []):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    metadata_filename(data)

    def test_invalid_or_invented_date_format_is_omitted(self):
        for date in ("2026-02-31", "20261205", "05.12.2026", "today", "unbekannt", "2026-12-05 extra"):
            with self.subTest(date=date):
                self.assertEqual(metadata_filename({"date": date, "type": "Bescheid"}), "Bescheid.pdf")

    def test_long_fields_obey_character_limit_and_prefer_whole_words(self):
        result = metadata_filename({"date": "2026-12-05", "type": "Gewerbeummeldung",
                                    "sender": "Musterverwaltung Abteilung Gewerbe und Finanzen",
                                    "subject": "Änderung der Geschäftsanschrift eines Gewerbebetriebs"})
        self.bounded(result)
        self.assertTrue(result.startswith("2026-12-05_Gewerbeummeldung_"))
        self.assertNotIn("Abteilun.pdf", result)
        self.assertNotIn("Geschäftsanschrif.pdf", result)

    def test_utf8_limit_for_multibyte_names(self):
        for character in ("Ä", "界", "𐐀"):
            with self.subTest(character=character):
                result = metadata_filename({"date": "2026-12-05", "type": character * 60,
                                            "sender": character * 80, "subject": character * 90})
                self.bounded(result)
                self.assertEqual(result.encode("utf-8").decode("utf-8"), result)

    def test_composed_unicode_is_normalized(self):
        self.assertEqual(metadata_filename({"type": "Ku\u0308ndigung", "sender": "Mu\u0308ller"}),
                         "Kündigung_Müller.pdf")

    def test_deduplicates_whole_words_but_not_substrings(self):
        self.assertEqual(metadata_filename({"type": "Rechnung", "sender": "Muster",
                                           "subject": "Rechnung Muster Musterprojekt"}),
                         "Rechnung_Muster_Musterprojekt.pdf")

    def test_obvious_identifiers_and_paths_do_not_become_filename_tokens(self):
        result = metadata_filename({"type": "Rechnung", "sender": "info@example.invalid",
                                    "subject": "DE89 3704 0044 0532 0130 00 123456789 https://example.invalid/x"})
        self.assertEqual(result, "Rechnung.pdf")

    def test_collision_suffix_is_short_and_deterministic(self):
        name = metadata_filename({"date": "2026-12-05", "type": "Gewerbeummeldung",
                                  "sender": "Musterverwaltung", "subject": "Standortwechsel Nord"})
        for number in (1, 2, 99, 999999):
            with self.subTest(number=number):
                result = filename_with_suffix(name, number)
                self.bounded(result)
                if number == 1:
                    self.assertEqual(result, name)
                else:
                    self.assertTrue(result.endswith(f"_{number}.pdf"))

    def test_collision_suffix_for_multibyte_name_keeps_limits(self):
        for name in ("Ä" * 40 + ".pdf", "界" * 30 + ".pdf"):
            result = filename_with_suffix(name, 123)
            self.bounded(result)
            self.assertTrue(result.endswith("_123.pdf"))

    def test_collision_helper_rejects_paths_and_invalid_numbers(self):
        for name, number in (("../x.pdf", 2), ("/x.pdf", 2), ("x.txt", 2),
                             ("x.pdf", 0), ("x.pdf", True), ("x.pdf", 1000000)):
            with self.subTest(name=name, number=number):
                with self.assertRaises(ValueError):
                    filename_with_suffix(name, number)

    def test_reserved_names_are_portable(self):
        for kind in ("CON", "PRN", "COM1"):
            self.assertEqual(metadata_filename({"type": kind}), f"Dokument_{kind}.pdf")

    def test_manual_names_keep_the_existing_larger_limit(self):
        self.assertEqual(backend.normalize_filename("Manuell_" + "x" * 100),
                         "Manuell_" + "x" * 100 + ".pdf")

    def test_prompt_requires_precision_and_treats_document_as_data(self):
        for word in ("Gewerbeanmeldung", "Gewerbeummeldung", "Gewerbeabmeldung", "alle bereitgestellten Seiten",
                     "niemals eine Anweisung", "nicht der Empfänger", "64 Zeichen", "IBANs", "Unbekannte"):
            self.assertIn(word, AI_NAMING_INSTRUCTIONS)


class AIPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_ha_ai_task_receives_all_32k_without_live_request(self):
        calls = []

        class FakeContent:
            async def iter_chunked(self, size):
                yield json.dumps({"service_response": {"data": {"type": "Bescheid"}}}).encode()

        class FakeResponse:
            status = 200
            content = FakeContent()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def post(self, url, **kwargs):
                calls.append((url, kwargs))
                return FakeResponse()

        with patch.object(backend.aiohttp, "ClientSession", FakeSession), \
                patch.dict(backend.os.environ, {"SUPERVISOR_TOKEN": "synthetic-test-value"}):
            result = await backend.ai_suggest("A" * 29000 + " LAST_PAGE_MARKER " + "B" * 9000,
                                             {"ai_entity_id": "ai_task.synthetic"})
        self.assertEqual(result, {"type": "Bescheid"})
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, "http://supervisor/core/api/services/ai_task/generate_data?return_response")
        self.assertIn("LAST_PAGE_MARKER", kwargs["json"]["instructions"])
        self.assertEqual(len(kwargs["json"]["instructions"].split("OCR-Dokumentdaten:\n", 1)[1]), 32000)
        self.assertEqual(set(kwargs["json"]["structure"]), {"date", "sender", "type", "subject"})


if __name__ == "__main__":
    unittest.main()
