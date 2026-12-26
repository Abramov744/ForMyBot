import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import funding_chart


class AprHistoryChartTests(unittest.TestCase):
    def render_chart(self, history):
        created = []
        real_subplots = funding_chart.plt.subplots

        def capture_subplots(*args, **kwargs):
            fig, ax = real_subplots(*args, **kwargs)
            created.append((fig, ax))
            return fig, ax

        with patch.object(funding_chart.plt, "subplots", side_effect=capture_subplots):
            path = funding_chart.build_apr_history_chart(history)
        self.assertIsNotNone(path)
        image = Path(path)
        self.addCleanup(image.unlink, missing_ok=True)
        self.assertEqual(image.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        return created[0][1]

    def assert_average(self, ax, expected):
        self.assertEqual(ax.get_title(), f"Средний APR за всё время: {expected:+.2f}%")
        lines = [line for line in ax.lines if line.get_label() == "Средний APR"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(list(lines[0].get_ydata()), [expected, expected])
        self.assertEqual(lines[0].get_linestyle(), "--")

    def test_average_of_available_daily_values(self):
        # Пропущенный день и неверные значения не влияют на среднее.
        history = [
            {"date_msk": date(2026, 12, 25), "apr_percent": -30},
            {"date_msk": date(2026, 12, 20), "apr_percent": 100},
            {"date_msk": date(2026, 12, 23), "apr_percent": 50},
            {"date_msk": date(2026, 12, 24), "apr_percent": float("nan")},
            {"date_msk": date(2026, 12, 21), "apr_percent": float("inf")},
        ]
        self.assert_average(self.render_chart(history), 40.0)

    def test_single_negative_day(self):
        history = [{"date_msk": date(2026, 12, 25), "apr_percent": -12.5}]
        ax = self.render_chart(history)
        self.assert_average(ax, -12.5)
        self.assertLessEqual(ax.get_xlim()[1] - ax.get_xlim()[0], 2)

    def test_empty_or_invalid_history(self):
        self.assertIsNone(funding_chart.build_apr_history_chart([]))
        invalid = [{"date_msk": date(2026, 12, 25), "apr_percent": float("nan")}]
        self.assertIsNone(funding_chart.build_apr_history_chart(invalid))


if __name__ == "__main__":
    unittest.main()
