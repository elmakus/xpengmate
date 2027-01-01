import io
import unittest
from unittest.mock import Mock, patch

from backfill_teslamate import Backfill, NOMINATIM, nominatim_origin


class GeocoderPolicyTest(unittest.TestCase):
    def test_endpoint_defaults_and_normalizes_origin(self):
        for v in (None, "", " "):
            self.assertEqual(nominatim_origin(v), NOMINATIM)
        self.assertEqual(nominatim_origin(" http://map.example:8181/ "), "http://map.example:8181")
        for value in ("map.example", "http://", "http://map.example:0", "http://map.example:65536",
                      "http://map.example:", "https://map.example/path", "https://map.example?",
                      "https://map.example/#", "http://local host", "ftp://map.example"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "NOMINATIM_API_HOST"):
                nominatim_origin(value)

    def test_private_origin_is_used_once_and_failure_is_not_forwarded_or_logged_in_detail(self):
        worker = object.__new__(Backfill)
        worker.geocode, worker.geocoder_origin = True, "http://map.example:8081"
        worker._geocodes, worker._last_geocode = 0, 0.0
        with patch("backfill_teslamate.urllib.request.build_opener") as build, patch("backfill_teslamate.time.sleep"):
            build.return_value.open.return_value = io.BytesIO(b'{"osm_id": 4, "osm_type": "way"}')
            self.assertEqual(worker._reverse_geocode(0, 0)["osm_id"], 4)
            self.assertTrue(build.return_value.open.call_args.args[0].full_url.startswith(worker.geocoder_origin + "/reverse?"))
            self.assertIsNone(build.call_args.args[0].redirect_request(None))
            build.return_value.open.side_effect = OSError("simulated error with request details")
            with self.assertLogs("xpengmate.backfill", "WARNING") as capture:
                self.assertIsNone(worker._reverse_geocode(0, 0))
            self.assertNotIn("request details", str(capture.output))
            self.assertEqual(build.return_value.open.call_count, 2)
            worker.geocode = False
            self.assertIsNone(worker._reverse_geocode(0, 0))
            self.assertEqual(build.return_value.open.call_count, 2)

    def test_non_identity_never_creates_an_address(self):
        worker = object.__new__(Backfill)
        worker.conn = Mock()
        for payload in ({}, {"osm_type": "unknown", "osm_id": 5}, {"osm_type": "node", "osm_id": -7},
                        {"osm_type": "way", "osm_id": True}, {"osm_id": 9}):
            self.assertIsNone(worker._insert_address(payload, 0, 0))
        worker.conn.cursor.assert_not_called()
