import sys
import unittest
from concurrent.futures import TimeoutError
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pi_client.qc_camera_focus import CameraFocus


class CameraFocusTests(unittest.TestCase):
    def setUp(self):
        self.camera = Mock()
        self.camera.camera_controls = {"AfMode": (0, 2, 0), "LensPosition": (0.0, 12.0, 1.0)}
        self.libcamera = SimpleNamespace(controls=SimpleNamespace(AfModeEnum=SimpleNamespace(Manual=0)))
        camera_module = patch.dict(sys.modules, {"libcamera": self.libcamera})
        camera_module.start()
        self.addCleanup(camera_module.stop)
        self.focus = CameraFocus(self.camera)

    def test_saved_focus_waits_for_lens_and_applies_once(self):
        self.camera.capture_metadata.side_effect = [
            {"LensPosition": 1.0}, {"LensPosition": 4.2}, {"LensPosition": 4.2},
        ]
        self.focus.lock(4.2)
        self.focus.lock(4.2)
        self.camera.set_controls.assert_called_once_with({"AfMode": 0, "LensPosition": 4.2})
        self.assertEqual(self.camera.capture_metadata.call_count, 3)

    def test_autofocus_preview_uses_measured_position_then_locks_it(self):
        position = 3.125
        self.camera.autofocus_cycle.return_value = True
        self.camera.capture_metadata.return_value = {"LensPosition": position}
        preview = self.focus.preview(1.0, autofocus=True)
        self.assertEqual(preview.position, position)
        self.assertIn("Autofocus complete", preview.autofocus_message)
        self.camera.set_controls.assert_called_once_with({"AfMode": 0, "LensPosition": position})
        self.assertEqual(self.camera.mock_calls[-1][0], "capture_array")

    def test_measurement_restores_saved_focus_after_unsaved_adjustment(self):
        self.camera.capture_metadata.side_effect = [
            {"LensPosition": 4.0}, {"LensPosition": 4.0}, {"LensPosition": 6.0},
            {"LensPosition": 6.0}, {"LensPosition": 4.0}, {"LensPosition": 4.0},
        ]
        self.focus.lock(4.0)
        self.focus.preview(6.0, autofocus=False)
        self.focus.lock(4.0)
        self.assertEqual(
            [call.args[0]["LensPosition"] for call in self.camera.set_controls.call_args_list], [4.0, 6.0, 4.0],
        )

    def test_autofocus_timeout_returns_to_previous_focus(self):
        self.camera.autofocus_cycle.side_effect = TimeoutError
        self.camera.capture_metadata.return_value = {"LensPosition": 4.0}
        preview = self.focus.preview(4.0, autofocus=True)
        self.assertEqual(preview.position, 4.0)
        self.assertIn("timed out", preview.autofocus_message)
        self.camera.cancel_all_and_flush.assert_called_once()
        self.camera.set_controls.assert_called_once_with({"AfMode": 0, "LensPosition": 4.0})

    def test_a_lens_that_does_not_settle_blocks_measurement(self):
        self.camera.capture_metadata.return_value = {"LensPosition": 0.0}
        with self.assertRaisesRegex(RuntimeError, "did not settle"):
            self.focus.lock(4.0)
        self.camera.capture_array.assert_not_called()
        self.assertIsNone(self.focus.locked_position)
