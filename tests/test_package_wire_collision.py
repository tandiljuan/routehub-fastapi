"""A package id equal to another delivery's id (lot 385, 13/12): the stop goes to the package's own delivery."""
import unittest

from libs.package_wire import build_package_id_to_delivery_id_map, resolve_delivery_id


class TestPackageIdCollision(unittest.TestCase):
    def test_package_id_wins_over_an_equal_delivery_id(self):
        rows = [
            (1102982, None, {"packages": [{"package_id": "1105902"}]}),   # its package is "1105902"
            (1105902, None, {"packages": [{"package_id": "752886"}]}),    # another delivery, id 1105902
        ]
        mapping = build_package_id_to_delivery_id_map(rows)
        self.assertEqual(resolve_delivery_id(mapping, "1105902"), 1102982)
        self.assertEqual(resolve_delivery_id(mapping, "752886"), 1105902)

    def test_order_of_rows_does_not_matter(self):
        rows = [
            (1105902, None, {"packages": [{"package_id": "752886"}]}),
            (1102982, None, {"packages": [{"package_id": "1105902"}]}),
        ]
        self.assertEqual(resolve_delivery_id(build_package_id_to_delivery_id_map(rows), "1105902"), 1102982)

    def test_a_bare_delivery_id_still_resolves(self):
        rows = [(42, None, {"packages": [{"package_id": "pkg-a"}]})]
        mapping = build_package_id_to_delivery_id_map(rows)
        self.assertEqual(resolve_delivery_id(mapping, "42"), 42)
        self.assertEqual(resolve_delivery_id(mapping, "pkg-a"), 42)


if __name__ == "__main__":
    unittest.main()
