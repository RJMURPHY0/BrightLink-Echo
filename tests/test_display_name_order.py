"""The email sign-off name comes from the person's first company, every time.

org_members was read with limit(1) and no order, so for someone in two
companies the database could answer with either name.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from supabase_client import SupabaseLogger


class _Query:
    """Answers like the database: rows in no useful order unless asked."""

    def __init__(self, rows):
        self.rows, self.orders, self.n = rows, [], None

    def table(self, _):
        return self

    def select(self, *_):
        return self

    def eq(self, *_):
        return self

    def order(self, col):
        self.orders.append(col)
        return self

    def limit(self, n):
        self.n = n
        return self

    def execute(self):
        rows = list(self.rows)
        for col in reversed(self.orders):
            rows.sort(key=lambda r: r[col])
        return type("R", (), {"data": rows[:self.n]})()


class DisplayNameOrderTests(unittest.TestCase):
    def test_earliest_membership_wins(self):
        first = {"created_at": "2026-05-01", "org_id": "z", "display_name": "Sam Jones"}
        later = {"created_at": "2026-11-01", "org_id": "a", "display_name": "S. Jones (Ltd)"}
        for rows in ([first, later], [later, first]):
            logger = SupabaseLogger("https://example.supabase.co", "anon-key")
            logger.set_client(_Query(rows))
            logger.set_user("uid-1")
            self.assertEqual(logger.fetch_user_display_name(), "Sam Jones")


if __name__ == "__main__":
    unittest.main()
