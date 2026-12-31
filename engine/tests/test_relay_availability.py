import unittest
from unittest.mock import patch
from xpeng_engine.proxy import ProviderProxy


class AvailabilityTest(unittest.TestCase):
    def test_failed_or_repeated_health_does_not_pause_age_or_imply_sleep(self):
        relay = ProviderProxy(upstream_url="http://example.invalid",upstream_token="",local_token="",port=0)
        with patch("xpeng_engine.proxy.time.monotonic",return_value=100):
            self.assertIsNone(relay.reported_state())
            relay._note_health({"state":"online","data_age_seconds":8})
            self.assertEqual(relay.reported_state(),"online")
        with patch("xpeng_engine.proxy.time.monotonic",return_value=1100):
            relay._note_health({"state":"online","data_age_seconds":8})
            self.assertEqual(relay.data_age,1008)
            self.assertIsNone(relay.reported_state())

    def test_cached_or_delayed_transport_cannot_refresh_freshness(self):
        relay = ProviderProxy(upstream_url="http://example.invalid",upstream_token="",local_token="",port=0)
        with patch("xpeng_engine.proxy.time.monotonic",return_value=100), patch("xpeng_engine.proxy.time.time",return_value=100000):
            relay._note_frame(100000000)
            self.assertEqual(relay.reported_state(),"online")
        with patch("xpeng_engine.proxy.time.monotonic",return_value=1101), patch("xpeng_engine.proxy.time.time",return_value=101001):
            relay._note_frame(100000000)
            self.assertIsNone(relay.reported_state())
            relay._note_frame(101001000)
            self.assertEqual(relay.reported_state(),"online")
