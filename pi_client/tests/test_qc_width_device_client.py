import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from pi_client.qc_width_device_client import QCDeviceClient, QCDeviceClientError, measurement_timestamp_utc


def response(body, status=200):
    return Mock(status_code=status, json=Mock(return_value=body))


def receipt(payload):
    return response({
        "success": True,
        "client_batch_id": payload["client_batch_id"],
        "rows_stored": len(payload["measurements"]),
    })


class QCDeviceClientTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "qc_device_config.json"
        self.config.write_text(json.dumps({
            "WIDTH_DEVICE_API_BASE": "https://qc.example.test",
            "WIDTH_DEVICE_TOKEN": "test-token",
            "WIDTH_QC_DB_PATH": "qc.sqlite3",
        }), encoding="utf-8")
        environment = patch.dict(os.environ, {
            "WIDTH_DEVICE_API_BASE": "",
            "WIDTH_DEVICE_TOKEN": "",
            "WIDTH_QC_DB_PATH": "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.client = QCDeviceClient(self.config)
        self.articles = [{"id": "article1", "article_number": "EL100"}]
        self.measurements = [
            {"width_mm": 8.25, "measured_at_utc": measurement_timestamp_utc(), "source": "automatic"},
            {"width_mm": 8.3, "measured_at_utc": measurement_timestamp_utc(), "source": "manual"},
        ]

    @patch("pi_client.qc_width_device_client.requests.request")
    def test_article_cache_survives_restart_and_refresh_error(self, request):
        request.return_value = response({"articles": self.articles})
        self.assertEqual(self.client.refresh_articles(), self.articles)
        request.assert_called_once_with(
            "GET", "https://qc.example.test/api/device/qc/articles",
            headers={"Authorization": "Bearer test-token"}, json=None,
            timeout=(5, 30), allow_redirects=False,
        )

        restarted = QCDeviceClient(self.config)
        request.return_value = response({"articles": [{"id": "broken"}]})
        with self.assertRaises(QCDeviceClientError):
            restarted.refresh_articles()
        self.assertEqual(restarted.cached_articles(), self.articles)

    @patch("pi_client.qc_width_device_client.requests.request")
    def test_article_refresh_uses_the_vercel_https_api_from_a_pasted_page_url(self, request):
        request.return_value = response({"articles": self.articles})
        for url in (
            "  http://width-tracker.vercel.app/qc-width-tracker/  ",
            "width-tracker.vercel.app/qc-width-tracker?from=2027-01-01",
        ):
            with self.subTest(url=url), patch.dict(os.environ, {"WIDTH_DEVICE_API_BASE": url}):
                client = QCDeviceClient(self.config)
                self.assertEqual(client.refresh_articles(), self.articles)
                self.assertEqual(request.call_args.args[1], "https://width-tracker.vercel.app/api/device/qc/articles")
                self.assertFalse(request.call_args.kwargs["allow_redirects"])

    @patch("pi_client.qc_width_device_client.requests.request")
    def test_http_400_identifies_the_failed_operation_and_keeps_a_saved_batch(self, request):
        request.return_value = Mock(status_code=400, json=Mock(side_effect=ValueError))
        with self.assertRaisesRegex(QCDeviceClientError, r"Article download failed \(HTTP 400\).*WIDTH_DEVICE_API_BASE"):
            self.client.refresh_articles()

        batch_id = self.client.enqueue_batch("article1", "BOX100", self.measurements)
        request.return_value = response({"message": "Invalid QC batch JSON."}, 400)
        result = self.client.sync_pending()
        self.assertEqual(result.error, "Batch upload failed (HTTP 400). Invalid QC batch JSON.")
        self.assertEqual(result.pending_count, 1)
        self.assertEqual(request.call_args.kwargs["json"]["client_batch_id"], batch_id)

    @patch("pi_client.qc_width_device_client.requests.request")
    def test_queued_batch_replays_same_content_when_upload_response_is_lost(self, request):
        batch_id = self.client.enqueue_batch("article1", "BOX100", self.measurements)
        request.side_effect = requests.Timeout()
        failed = self.client.sync_pending()
        self.assertEqual(failed.pending_count, 1)
        self.assertIsNotNone(failed.error)
        original_payload = request.call_args.kwargs["json"]

        restarted = QCDeviceClient(self.config)
        request.side_effect = None
        request.return_value = receipt(original_payload)
        delivered = restarted.sync_pending()
        self.assertEqual(request.call_args.kwargs["json"], original_payload)
        self.assertEqual(original_payload["measurements"], self.measurements)
        self.assertEqual(delivered.uploaded_count, 1)
        self.assertEqual(delivered.uploaded_batch_ids, (batch_id,))
        self.assertEqual(delivered.pending_count, 0)

    @patch("pi_client.qc_width_device_client.requests.request")
    def test_sync_preserves_unacknowledged_batches_and_new_local_saves(self, request):
        first = self.client.enqueue_batch("article1", "BOX100", self.measurements)
        second = self.client.enqueue_batch("article1", "BOX101", self.measurements)

        def record_response(*args, json, **kwargs):
            if json["client_batch_id"] == first:
                self.client.enqueue_batch("article1", "BOX102", self.measurements)
                return response({"message": "Batch ID already exists"}, 409)
            return receipt(json)

        request.side_effect = record_response
        delivered = self.client.sync_pending()
        self.assertEqual(delivered.uploaded_batch_ids, (second,))
        self.assertEqual(delivered.pending_count, 2)

        request.side_effect = None
        request.return_value = response({"success": True})
        unconfirmed = self.client.sync_pending()
        self.assertEqual(unconfirmed.uploaded_batch_ids, ())
        self.assertEqual(unconfirmed.pending_count, 2)


if __name__ == "__main__":
    unittest.main()
