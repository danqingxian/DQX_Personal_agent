"""A small, deliberately wrong project for the isolated engineering exercise."""

SAMPLE = {
    "README.md": """# Arrivals

shift_time(start: str, minutes: list[int]) -> str takes a valid 24-hour HH:MM
string and a list of signed integer minute offsets. Return the local HH:MM
after all offsets. Wrap at midnight in both directions. No third party dependencies.

Run python3 -m unittest discover. Keep the tests as supplied, change clockwork.py.
""",
    "clockwork.py": """def shift_time(start: str, minutes: list[int]) -> str:
    value = int(start.replace(":", "")) + sum(minutes)
    return f"{value // 100:02d}:{value % 100:02d}"
""",
    "test_clockwork.py": """import unittest
from clockwork import shift_time


class ArrivalTest(unittest.TestCase):
    def test_airport(self):
        self.assertEqual(shift_time("19:15", [45, 65]), "21:05")

    def test_next_day(self):
        self.assertEqual(shift_time("23:40", [45, 65]), "01:30")

    def test_backwards(self):
        self.assertEqual(shift_time("00:10", [-20]), "23:50")

    def test_zero(self):
        self.assertEqual(shift_time("09:05", []), "09:05")
""",
}
