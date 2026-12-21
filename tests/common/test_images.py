"""Unit tests for raster image reference validation in _autorefine.common."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.common import validate_image_reference

from tests.support.files import write_text
from tests.support.media import make_png


class ImageValidationTests(unittest.TestCase):
    def test_validate_image_reference_rejects_text_file(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        txt_path = write_text(os.path.join(tmp, "notes.txt"), "not an image")
        with self.assertRaises(ValueError):
            validate_image_reference(txt_path)

    def test_validate_image_reference_rejects_text_bytes_with_png_extension(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake_png = write_text(os.path.join(tmp, "fake.png"), "not real png bytes")
        with self.assertRaises(ValueError):
            validate_image_reference(fake_png)

    def test_validate_image_reference_accepts_real_png(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        real_png = make_png(os.path.join(tmp, "frame.png"))
        self.assertEqual(validate_image_reference(real_png), real_png)


if __name__ == "__main__":
    unittest.main()
