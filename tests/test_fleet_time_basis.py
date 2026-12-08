"""A saved fleet keeps what its max time measures (route.time_basis) through save and read."""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("RDBMS_URL", "sqlite://")

from pydantic import ValidationError

from models.fleet import FleetCreate
from models.lot_config import FleetRunProfileJSON


class FleetTimeBasisTest(unittest.TestCase):
    def _stored(self, route: dict) -> dict | None:
        body = FleetCreate.model_validate({"name": "f", "vehicles": [{"id": "1", "qty": 2, "route": route}]})
        profile = body.vehicles[0].to_run_profile()
        column = FleetRunProfileJSON()
        saved = column.process_bind_param(profile, None)
        read = column.process_result_value(saved, None)
        return read.route.model_dump(exclude_none=True) if read and read.route else None

    def test_driving_survives_save_and_read(self) -> None:
        self.assertEqual(self._stored({"time_max": 300, "time_unit": "MINUTE", "time_basis": "driving"}),
                         {"time_max": 300, "time_unit": "MINUTE", "time_basis": "driving"})

    def test_basis_alone_is_kept(self) -> None:
        self.assertEqual(self._stored({"time_basis": "workday"}), {"time_basis": "workday"})

    def test_absent_stays_absent(self) -> None:
        self.assertEqual(self._stored({"time_max": 300}), {"time_max": 300})

    def test_unknown_value_is_refused(self) -> None:
        with self.assertRaises(ValidationError):
            FleetCreate.model_validate({"name": "f", "vehicles": [{"id": "1", "qty": 1, "route": {"time_basis": "parking"}}]})


if __name__ == "__main__":
    unittest.main()
