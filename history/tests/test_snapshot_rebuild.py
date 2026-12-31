import unittest
from unittest.mock import patch
from xpeng_api import ApiError, XpengDataApi
from api_import import validated_rows


class SnapshotTests(unittest.TestCase):
    def test_incomplete_pagination_must_not_look_complete(self):
        client = XpengDataApi("http://example.invalid", "test")
        invalid = (({"data":[],"pagination":{"has_more":True}},),
                   ({"data":[]},),
                   ({"data":[{"id":1}],"pagination":{"has_more":True,"next_cursor":"r"}},)*2)
        for pages in invalid:
            with self.subTest(pages=pages), patch.object(client,"_request",side_effect=pages):
                with self.assertRaises(ApiError):
                    list(client.pages("trips"))

    def test_duplicate_conflict_or_foreign_row_invalidates_whole_collection(self):
        row = {"vin":"CAR","started_at":"2025-01-01T01:00:00Z","ended_at":"2025-01-01T02:00:00Z","id":7}
        self.assertEqual(validated_rows([row,dict(row)],"CAR","trips"),[row])
        for other in (dict(row,vin="OTHER"),dict(row,vin=""),dict(row,id=8),dict(row,ended_at=None)):
            with self.subTest(other=other), self.assertRaises(ValueError):
                validated_rows([row,other],"CAR","trips")
