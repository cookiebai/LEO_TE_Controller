import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integration.manual_integrate import clear_measurements


class TestManualResult(unittest.TestCase):
    def test_overwrite_only_generated_current_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'baseline.json').write_text('{}')
            (root/'comparison.json').write_text('{}')
            (root/'collected').mkdir()
            (root/'collected'/'sample.json').write_text('{}')
            (root/'other.txt').write_text('keep')
            with patch('integration.manual_integrate.RESULT',root):
                clear_measurements()
            self.assertFalse((root/'baseline.json').exists())
            self.assertFalse((root/'comparison.json').exists())
            self.assertFalse((root/'collected').exists())
            self.assertEqual((root/'other.txt').read_text(),'keep')
