"""A lot whose fleet was deleted while the engine was planning it (lot 350: the web deleted the run-only fleet).

GET /lots/{id}/plan used to answer 500 (`'NoneType' object has no attribute 'vehicles'`) and the finished routes were
lost. They are stored with the vehicles the company's catalog knows; a type it does not know keeps its name only.
"""
from fastapi import HTTPException
from sqlmodel import select

import routes.delivery_lots as lots_route
from libs.optimizer.models import ResultSet
from models.delivery_lot import DeliveryLot
from models.delivery_plan import DeliveryPath
from models.enum import DeliveryLotState
from models.vehicle import Vehicle
from tests.test_plan_failure import FakeOptimizer, _LotPlanCase


def _route(route_id, vehicle_type):
    return {"route_id": route_id, "vehicle_type": vehicle_type, "total_distance_km": 1.0,
            "route_geometry": [[-34.6, -58.4]], "optimized_waypoints": []}


RESULT = ResultSet.model_validate({
    "status": "completed",
    "routes": [_route("r1", "FURGÓN"), _route("r2", "FURGÓN #2")],  # the engine echoes the types in upper case
    "totals": {"total_routes": 2, "total_points": 0},
})


class TestPlanWithoutFleet(_LotPlanCase):
    def _lot_without_fleet(self, state):
        lot_id = self._seed(state)
        self.db.add(Vehicle(id=66, company_id=1, name="Furgón", type="VAN"))
        self.db.add(Vehicle(id=67, company_id=2, name="Furgón #2", type="VAN"))  # another company's
        lot = self.db.get(DeliveryLot, lot_id)
        lot.fleet_id = None
        self.db.add(lot)
        self.db.commit()
        self.db.expire_all()
        return lot_id

    def test_the_finished_routes_are_stored(self):
        lot_id = self._lot_without_fleet(DeliveryLotState.PROCESSING)
        status, body = self._get_plan(lot_id, FakeOptimizer(plan_result=RESULT))
        self.assertEqual((status, body["state"]), (200, "PROCESSED"))
        self.assertEqual([r["route_id"] for r in body["routes"]], ["r1", "r2"])
        self.assertEqual(self._state(lot_id), DeliveryLotState.PROCESSED)
        paths = self.db.exec(select(DeliveryPath).order_by(DeliveryPath.id)).all()
        self.assertEqual([(p.vehicle_id, p.route_data["vehicle_type"]) for p in paths],
                         [(66, "FURGÓN"), (None, "FURGÓN #2")])

    def test_planning_it_again_asks_for_vehicles(self):
        lot_id = self._lot_without_fleet(DeliveryLotState.UNPROCESSED)
        with self.assertRaises(HTTPException) as caught:
            lots_route.build_lot_plan_context(self.db, self.db.get(DeliveryLot, lot_id))
        self.assertEqual(caught.exception.status_code, 422)
