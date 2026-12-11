"""Offline Base upload routing and verification tests."""

import json
import unittest
from unittest.mock import patch

from ocr_lab.publish import PublishError, publish_results


def audit(sequence, severity, values):
    return {"_severity": severity, "_master_row": sequence + 1,
            "单号(总表)": "2026-DM-0001", "样品序号(总表)": sequence,
            "_upload_fields": values}


class PublishTests(unittest.TestCase):
    def test_green_and_yellow_write_only_valid_ocr_fields(self):
        stored = {"recA": {"细菌总数-ocr": None, "真菌总数-ocr": None},
                  "recB": {"细菌总数-ocr": None, "真菌总数-ocr": None}}
        writes = []

        def cli(argv):
            command = argv[1]
            if command == "+field-list":
                return {"fields": [{"name": name, "type": "text"}
                                   for name in ("细菌总数-ocr", "真菌总数-ocr")]}
            if command == "+record-search":
                self.assertNotIn("--view-id", argv)
                return {"fields": ["单号", "样品序号"],
                        "record_id_list": ["recA", "recB"],
                        "data": [["2026-DM-0001", "1"], ["2026-DM-0001", "2"]],
                        "has_more": False}
            if command == "+record-batch-update":
                update = json.loads(argv[argv.index("--json") + 1])["update_records"]
                writes.append(update)
                for record_id, values in update.items():
                    stored[record_id].update(values)
                return {"ignored_fields": []}
            if command == "+record-get":
                ids = [argv[i + 1] for i, word in enumerate(argv[:-1]) if word == "--record-id"]
                return {"fields": ["细菌总数-ocr", "真菌总数-ocr"],
                        "record_id_list": ids,
                        "data": [[stored[record_id]["细菌总数-ocr"], stored[record_id]["真菌总数-ocr"]]
                                 for record_id in ids]}
            self.fail(command)

        records = [audit(1, "normal", {"细菌总数-ocr": "<10", "真菌总数-ocr": "3.5×10³"}),
                   audit(2, "review", {"细菌总数-ocr": "15"}),
                   audit(3, "exception", {"细菌总数-ocr": "999"})]
        with patch("ocr_lab.publish._call", side_effect=cli):
            self.assertEqual(publish_results(records), 2)
        self.assertEqual(writes, [{"recA": {"细菌总数-ocr": "<10", "真菌总数-ocr": "3.5×10³"},
                                   "recB": {"细菌总数-ocr": "15"}}])
        self.assertIsNone(stored["recB"]["真菌总数-ocr"])

    def test_duplicate_remote_key_stops_before_any_write(self):
        calls = []

        def cli(argv):
            calls.append(argv[1])
            if argv[1] == "+field-list":
                return {"fields": [{"name": name, "type": "text"}
                                   for name in ("细菌总数-ocr", "真菌总数-ocr")]}
            return {"fields": ["单号", "样品序号"],
                    "record_id_list": ["recA", "recB"],
                    "data": [["2026-DM-0001", "1"], ["2026-DM-0001", "1"]],
                    "has_more": False}

        with patch("ocr_lab.publish._call", side_effect=cli):
            with self.assertRaisesRegex(PublishError, "匹配到 2 行"):
                publish_results([audit(1, "normal", {"细菌总数-ocr": "20"})])
        self.assertNotIn("+record-batch-update", calls)

    def test_red_rows_never_query_or_write(self):
        with patch("ocr_lab.publish._call") as cli:
            self.assertEqual(publish_results([audit(1, "exception", {"细菌总数-ocr": "99"})]), 0)
            cli.assert_not_called()


if __name__ == "__main__":
    unittest.main()
