"""A status code is liveness only; this probe does not carry credentials."""
from io import BytesIO
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from healthcheck import alive


class LivenessProbe(unittest.TestCase):
    def test_normal_local_response_is_closed(self):
        response=BytesIO()
        response.status=200
        def open_local(url, *, timeout):
            self.assertEqual((url,timeout),("http://127.0.0.1:8100/status",4))
            return response
        self.assertTrue(alive(open_local))
        self.assertTrue(response.closed)

    def test_protected_listener_and_failed_listener_are_distinct(self):
        for status,expected in [(401,True),(404,False),(503,False)]:
            body=BytesIO()
            with patch("urllib.request.urlopen",side_effect=HTTPError("http://127.0.0.1",status,"",{},body)) as opener:
                self.assertEqual(alive(opener),expected)
            self.assertTrue(body.closed)
        with patch("urllib.request.urlopen",side_effect=URLError("unavailable")) as opener:
            self.assertFalse(alive(opener))
