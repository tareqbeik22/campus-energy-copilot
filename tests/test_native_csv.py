"""Exercise reporting-format parity and strict time handling with staged files."""
import csv
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))
from run_native_csv import HR, IDEAL, check_native_csv


class NativeCSVTests(unittest.TestCase):
    def sample(self, root, hours=72, shift=0):
        path = root / 'eplusout.csv'
        rows = []
        with path.open('w', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(['Date/Time', f'{IDEAL.upper()}:{HR} [W](Hourly)'])
            for i in range(hours):
                stamp = datetime(2001, 1, 1) + timedelta(hours=i)
                value = 1800 + i
                writer.writerow([f' {stamp:%m/%d}  {stamp.hour + 1:02}:00:00', value + shift])
                rows.append({'hour_index': i + 1, HR: value})
        return path, rows

    def test_parity_and_midnight(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = check_native_csv(*self.sample(root), root)
            self.assertTrue(result['csv_sql_passed'])
            self.assertEqual(result['converted_hours'], 72)
            self.assertEqual(result['first_interval_start_utc'], '2001-01-01T05:00:00Z')
            self.assertEqual(result['last_interval_start_utc'], '2001-01-04T04:00:00Z')
            with (root / 'energyplus_utc.csv').open(newline='') as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[23]['interval_start_utc'], '2001-01-02T04:00:00Z')
            self.assertEqual(rows[24]['interval_start_utc'], '2001-01-02T05:00:00Z')

    def test_numeric_disagreement_blocks_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = check_native_csv(*self.sample(root, shift=0.02), root)
            self.assertFalse(result['csv_sql_passed'])

    def test_missing_hour_blocks_conversion(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaisesRegex(ValueError, 'found 71'):
                check_native_csv(*self.sample(root, hours=71), root)

    def test_extended_csv_alignment(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = check_native_csv(*self.sample(root, hours=336), root, hours=336)
            self.assertEqual(result['converted_hours'], 336)
            self.assertEqual(result['last_interval_start_utc'], '2001-01-15T04:00:00Z')
            self.assertTrue(result['csv_sql_passed'])
