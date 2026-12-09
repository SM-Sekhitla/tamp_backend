"""Pure algorithm regression tests; no database or external APIs required.
Run: .venv/bin/python -m unittest tests.return_loads_unit -v
"""
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from app.services.return_loads import project, recommend, DEFAULTS, ACTIVE
from app.services.matching import DEFAULT_MATCHING_CONFIG

POINT = {"lat": -25.75, "lng": 28.23, "label": "Pretoria", "province": "GP"}

class ReturnLoadTests(unittest.TestCase):
    def setUp(self):
        self.current = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
        self.truck = dict(id="T1", registration="TEST GP", status="ON_TRIP", bodyType="TAUTLINER", payloadCapacityKg=30000,
            currentLocation=POINT, availableFrom="2026-12-04T06:00:00Z", availableTo="2026-12-06T18:00:00Z",
            licenceNumber="LIC1", licenceExpiry="2027-12-31", documents=["a", "b", "c"], vehicleVerification="VERIFIED", preferredLanes=[])
        self.trip = dict(id="TP1", etaAt=None)
        self.load = dict(id="L2", origin=POINT, destination=POINT, weightKg=25000, cargoType="GENERAL_PALLETISED",
            pickupWindow={"from": "2026-12-04T14:00:00Z", "to": "2026-12-04T20:00:00Z"}, deliveryBy="2026-12-05T18:00:00Z")
        self.active_load = dict(destination=POINT, deliveryBy="2026-12-04T12:00:00Z")
        self.party = {"verification": "VERIFIED", "ratingAvg": 5}
        self.config = deepcopy(DEFAULT_MATCHING_CONFIG)
        self.config["minimumScore"] = 0
    def result(self):
        projection = project(self.trip, self.active_load, self.truck, DEFAULTS, self.current)
        return recommend(self.load, self.truck, self.trip, projection, DEFAULTS, self.party, self.party, self.config)
    def test_actual_completion_ignores_deadline_eta_and_later_events(self):
        from app.services.return_reservations import completion_projection
        parent = {"events": [
            {"status": "COMPLETED", "at": "2026-12-04T07:00:00Z"},
            {"status": "NOTE", "at": "2026-12-04T15:00:00Z"}],
            "etaAt": "2026-12-05T20:00:00Z"}
        result = completion_projection(parent, self.active_load, DEFAULTS, self.current)
        self.assertEqual(result["completedAt"], "2026-12-04T07:00:00+00:00")
        self.assertEqual(result["readyAt"], "2026-12-04T08:00:00+00:00")
        self.assertEqual(result["basis"], "ACTUAL_COMPLETION")

    def test_approved_late_handover_preserves_window_and_compliance(self):
        projection = {"readyAt": "2026-12-04T21:00:00Z", "location": POINT}
        def candidate(**kwargs):
            return recommend(self.load, self.truck, self.trip, projection, DEFAULTS,
                             self.party, self.party, self.config, **kwargs)
        self.assertIsNone(candidate())
        accepted = candidate(approved_handover=True)
        self.assertIsNotNone(accepted)
        self.assertEqual(accepted["pickupWindow"]["to"], "2026-12-04T20:00:00Z")
        self.assertLess(accepted["pickupBufferMinutes"], 0)
        self.truck["vehicleVerification"] = "REJECTED"
        self.assertIsNone(candidate(approved_handover=True))
        self.truck["vehicleVerification"] = "VERIFIED"
        self.truck["payloadCapacityKg"] = 1000
        self.assertIsNone(candidate(approved_handover=True))

    def test_projection_adds_turnaround_at_final_destination(self):
        p=project(self.trip, self.active_load, self.truck, DEFAULTS, self.current)
        self.assertEqual(p["readyAt"], "2026-12-04T13:00:00+00:00")
        self.assertEqual(p["location"], POINT)
    def test_terminal_projection_is_not_available_for_new_reservations(self):
        for status in ("CANCELLED", "COMPLETED"):
            self.trip["status"]=status
            self.assertIsNone(project(self.trip,self.active_load,self.truck,DEFAULTS,self.current))

    def test_pickup_eta_cannot_bring_final_availability_forward(self):
        self.trip["etaAt"]="2026-12-04T09:00:00Z"
        self.assertEqual(project(self.trip, self.active_load, self.truck, DEFAULTS, self.current)["readyAt"], "2026-12-04T13:00:00+00:00")
    def test_delayed_eta_moves_availability_later(self):
        self.trip["etaAt"]="2026-12-04T18:00:00Z"
        self.assertEqual(project(self.trip, self.active_load, self.truck, DEFAULTS, self.current)["readyAt"], "2026-12-04T19:00:00+00:00")
    def test_missing_or_overdue_completion_is_not_promised(self):
        for delivery in (None, "2026-12-03T12:00:00Z"):
            self.active_load["deliveryBy"]=delivery
            self.assertIsNone(project(self.trip,self.active_load,self.truck,DEFAULTS,self.current))
    def test_recommendation_preserves_real_truck(self):
        before=deepcopy(self.truck)
        result=self.result()
        self.assertIsNotNone(result)
        self.assertEqual(result["emptyKm"],0)
        self.assertTrue(result["planningEstimate"])
        self.assertEqual(self.truck,before)
    def test_late_pickup_is_rejected(self):
        self.load["pickupWindow"]["to"]="2026-12-04T12:30:00Z"
        self.assertIsNone(self.result())
    def test_radius_is_enforced(self):
        self.load["origin"]={**POINT,"lat":-33.9,"lng":18.4}
        self.assertIsNone(self.result())
    def test_capacity_body_and_verification_are_enforced(self):
        for key,value in (("payloadCapacityKg",1000),("bodyType","TANKER"),("vehicleVerification","PENDING"),("licenceNumber","")):
            original=self.truck[key];self.truck[key]=value
            self.assertIsNone(self.result(),key)
            self.truck[key]=original
    def test_platform_minimum_score_is_enforced(self):
        self.config["minimumScore"]=100
        self.assertIsNone(self.result())
    def test_volume_and_end_of_availability_are_enforced(self):
        self.load["volumeM3"]=60
        self.truck["volumeCapacityM3"]=20
        self.assertIsNone(self.result())
        del self.load["volumeM3"]
        self.truck["availableTo"]="2026-12-04T21:00:00Z"
        self.assertIsNone(self.result())
    def test_always_available_can_extend_past_old_window(self):
        self.truck.update(alwaysAvailable=True, availableTo="2026-12-03T18:00:00Z")
        self.assertIsNotNone(self.result())


class OrganisationRecommendationsTests(unittest.TestCase):
    """Exercise the record joins and organisation-scoped query orchestration."""
    setUp = ReturnLoadTests.setUp

    def listing(self, *, reserved=False, disabled=False, status="IN_TRANSIT", far_away=False, has_candidate=True):
        from types import SimpleNamespace as Row
        from unittest.mock import MagicMock, patch
        from app.services.return_loads import list_recommendations
        truck={**self.truck,"transporterId":"C1"}
        if far_away:
            truck["currentLocation"]={**POINT,"lat":-33.9,"lng":18.4}
        match={"id":"M1","truckPostingId":"T1","loadId":"L1","status":"CONFIRMED"}
        trip={**self.trip,"matchId":"M1","status":status}
        active={**self.active_load,"id":"L1","ownerId":"O1","status":"CONFIRMED"}
        candidate={**self.load,"ownerId":"O1","status":"POSTED"}
        db=MagicMock(); db.info={"active_organisation_id":"ORG1"}; db.get.return_value=None
        db.scalars.side_effect=[
            [Row(data=truck)], [Row(id="M1",data=match)], [Row(match_id="M1",data=trip)],
            [Row(key="return-load:T1",value={**DEFAULTS,"enabled":not disabled})],
            [Row(data={"truckId":"T1","loadId":"OTHER","status":"RESERVED"})] if reserved else [],
            [Row(id="L1",data=active)] + ([Row(id="L2",data=candidate)] if has_candidate else []),
            [Row(id="C1",data=self.party),Row(id="O1",data=self.party)],
            [],  # No future reservations in these recommendation fixtures.
        ]
        with patch('app.services.return_loads.now',return_value=self.current):
            response=list_recommendations(db,Row(id="C1"))
        first_query=db.scalars.call_args_list[0].args[0]
        self.assertIn("organisation_id",str(first_query))
        self.assertIn("ORG1",first_query.compile().params.values())
        return response
    def test_recommends_before_departure_and_at_every_journey_stage(self):
        for status in sorted(ACTIVE):
            with self.subTest(status=status):
                response=self.listing(status=status, far_away=True)
                self.assertEqual(response["total"],1)
                item=response["items"][0]
                self.assertEqual(item["emptyKm"],0)  # Final destination, not live position.
                self.assertEqual(item["parentTripStatus"],status)
                self.assertEqual(item["planningPhase"],"BEFORE_DEPARTURE" if status=="SCHEDULED" else "DURING_JOURNEY")

    def test_newly_posted_load_appears_on_next_read_before_departure(self):
        self.assertEqual(self.listing(status="SCHEDULED",has_candidate=False)["total"],0)
        self.assertEqual(self.listing(status="SCHEDULED",has_candidate=True)["total"],1)

    def test_terminal_trips_do_not_reserve_future_work(self):
        for status in ("COMPLETED","CANCELLED"):
            self.assertEqual(self.listing(status=status)["total"],0)

    def test_scheduled_trip_can_plan_days_in_advance(self):
        self.current=self.current.replace(day=1)
        self.assertEqual(self.listing(status="SCHEDULED",far_away=True)["total"],1)

    def test_explains_pickup_before_current_deadline_and_turnaround(self):
        self.load["pickupWindow"]["to"]="2026-12-04T12:30:00Z"
        response=self.listing(status="SCHEDULED")
        self.assertEqual(response["items"],[])
        check=response["diagnostics"][0]
        self.assertEqual(check["readyAt"],"2026-12-04T13:00:00+00:00")
        self.assertEqual(check["reasons"][0]["code"],"PICKUP_TIMING")
        self.assertNotIn("ownerId",str(check))

    def test_december_10_pickup_closes_before_outbound_deadline(self):
        self.current=self.current.replace(day=8)
        self.active_load["deliveryBy"]="2026-12-10T17:00:00+02:00"
        self.load["pickupWindow"]={"from":"2026-12-10T10:00:00+02:00","to":"2026-12-10T14:00:00+02:00"}
        self.load["deliveryBy"]="2026-12-11T17:00:00+02:00"
        self.truck["alwaysAvailable"]=True
        response=self.listing(status="SCHEDULED")
        self.assertEqual(response["items"],[])
        self.assertEqual(response["diagnostics"][0]["readyAt"],"2026-12-10T18:00:00+02:00")
        self.assertEqual(response["diagnostics"][0]["reasons"][0]["code"],"PICKUP_TIMING")
        self.load["pickupWindow"]={"from":"2026-12-10T19:00:00+02:00","to":"2026-12-10T22:00:00+02:00"}
        self.assertEqual(self.listing(status="SCHEDULED")["total"],1)

    def test_explains_conflicting_reservation_and_disabled_preferences(self):
        self.assertEqual(self.listing(reserved=True)["diagnostics"][0]["reasons"][0]["code"],"OTHER_RESERVATION")
        self.assertEqual(self.listing(disabled=True)["diagnostics"][0]["reasons"][0]["code"],"DISABLED")

    def test_explains_failed_vehicle_requirements(self):
        self.truck["payloadCapacityKg"]=1000
        check=self.listing()["diagnostics"][0]
        self.assertEqual(check["reasons"][0]["code"],"VEHICLE_REQUIREMENTS")
        self.assertIn("Payload capacity",check["reasons"][0]["message"])

    def test_join_projects_truck_via_match(self):
        response=self.listing()
        self.assertEqual(response["total"],1)
        self.assertEqual(response["items"][0]["truckId"],"T1")
        self.assertEqual(response["items"][0]["tripId"],"TP1")
    def test_other_reservation_prevents_planning(self):
        self.assertEqual(self.listing(reserved=True)["items"],[])
    def test_disabled_truck_is_not_recommended(self):
        self.assertEqual(self.listing(disabled=True)["items"],[])

if __name__ == "__main__": unittest.main()


class ReturnHandoverReconcileTests(unittest.TestCase):
    def test_completed_parent_recovers_only_timing_review_and_activates_once(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from app.services.return_reservations import reconcile
        row = SimpleNamespace(status="NEEDS_REVIEW", parent_trip_id="TP-parent", data={
            "ownerApproval": {"at": "approved"}, "transporterApproval": {"at": "approved"},
            "history": [{"detail": "The current delivery estimate needs updating"}],
        })
        db = MagicMock()
        db.scalars.side_effect = lambda query: [row] if row.status != "ACTIVATED" else []
        db.begin_nested.side_effect = lambda: nullcontext()
        def activate(db, item):
            item.status = "ACTIVATED"
        with patch("app.services.domain.lock_domain"), patch(
            "app.services.return_reservations.needed",
            return_value=SimpleNamespace(data={"status": "COMPLETED"}),
        ), patch("app.services.return_reservations.activate", side_effect=activate) as activation:
            reconcile(db)
            reconcile(db)
            self.assertEqual(activation.call_count, 1)
        # Changed terms and unapproved requests must remain under review.
        row.status = "NEEDS_REVIEW"
        row.data["history"] = [{"detail": "Load or vehicle terms changed"}]
        with patch("app.services.domain.lock_domain"), patch(
            "app.services.return_reservations.needed",
            return_value=SimpleNamespace(data={"status": "COMPLETED"}),
        ), patch("app.services.return_reservations.activate") as activation:
            reconcile(db)
            activation.assert_not_called()

    def test_missing_actual_completion_is_not_replaced_with_estimate(self):
        from app.core.errors import AppError
        from app.services.return_reservations import completion_projection
        with self.assertRaises(AppError):
            completion_projection({"events": []}, {"destination": POINT}, DEFAULTS,
                                  datetime(2026, 12, 4, tzinfo=timezone.utc))
