"""Check saved plot formats without a run directory or a display."""
import tempfile
import unittest
from pathlib import Path

from matplotlib.figure import Figure

from VRTstatistics.datastore import DataStoreError
from VRTstatistics.plots import publish_plots


class PublishPlotsTest(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.axes = [Figure().subplots()]

    def save(self, name, **kwargs):
        publish_plots(self.axes, dirname=self.directory, file_name=name,
                      saveplot=True, showplot=False, **kwargs)
        return (Path(self.directory) / name).read_bytes()

    def test_png_from_extension(self):
        self.assertTrue(self.save("plot.png").startswith(b"\x89PNG\r\n\x1a\n"))

    def test_matching_format_ignores_case_and_accepts_aliases(self):
        self.assertTrue(self.save("plot.PNG", format="png").startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(self.save("plot.jpg", format="jpeg").startswith(b"\xff\xd8"))

    def test_multiple_figures_require_pdf(self):
        self.axes.append(Figure().subplots())
        self.assertTrue(self.save("plots.PDF").startswith(b"%PDF-"))
        with self.assertRaises(DataStoreError):
            self.save("plots.png")

    def test_invalid_format_leaves_existing_file_untouched(self):
        for name, options in [("plot", {}), ("plot.unknown", {}), ("plot.png", {"format": "pdf"})]:
            with self.subTest(name=name):
                path = Path(self.directory) / name
                path.write_bytes(b"original")
                with self.assertRaises(DataStoreError):
                    self.save(name, **options)
                self.assertEqual(path.read_bytes(), b"original")
