from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from domain import batch, cloth_ledger, stage_handoffs, wind_windows
from runtime.dispatch import invoke
from runtime.errors import BusinessError
from runtime.storage import connect
from tests.support import ShoreCase

AS_OF = 26500
STARTS, ENDS = 28000, 30000


class BatchPlanningTest(ShoreCase):
    def setUp(self):
        # Blank store: the batch fixtures build only the positions and cloths they need.
        super().setUp()
        for table in ("stage_observations", "site_obstructions", "reshuffle_signatures",
                      "stage_clearances", "field_markers", "reroute_quotes",
                      "cloth_checks", "wind_cloths", "wind_bulletins",
                      "position_rigs", "post_uses", "shore_positions"):
            self.db.execute(f"DELETE FROM {table}")
        self.db.commit()

    def _position(self, code, sector, capacity, orientation, retained_first, gust=9.0):
        conn = self.db
        conn.execute(
            "INSERT INTO shore_positions VALUES(?,?,?,?,?,?,'ready',1)",
            (code, sector, f"位 {code}", orientation, capacity, "baffle"),
        )
        conn.execute("INSERT INTO post_uses VALUES(?,?)", (code, "backdrop"))
        conn.execute("INSERT INTO position_rigs VALUES(?,?)", (code, "rail"))
        for ix in range(10):
            conn.execute(
                "INSERT INTO stage_observations VALUES(?,?,?,?,?,?)",
                (f"ARCH-{code}-{ix}", code, "backdrop", 16000 + ix * 530,
                 gust, int(ix < retained_first)),
            )
        conn.commit()

    def _wind(self, code, sector):
        wind_windows.add(self.db, {
            "bulletin": code, "sector": sector, "starts": 27000, "ends": 33000,
            "observed": 25000, "direction": 90, "gust": 9, "previous_version": 0,
        })
        self.db.commit()

    def _cloth(self, code, ref):
        self.db.execute(
            "INSERT INTO wind_cloths VALUES(?, 'backdrop',14,8,'rail','stored',1)", (code,),
        )
        self.db.execute(
            "INSERT INTO cloth_checks VALUES(?,?,?,?,?,?)", (ref, code, 26000, "rail", 1, 1),
        )
        self.db.commit()

    def _docket(self, code, cloth, crowd=10):
        result = stage_handoffs.open_docket(self.db, {
            "docket": code, "cloth": cloth, "starts": STARTS, "ends": ENDS,
            "crowd": crowd, "origin_sector": "NORTH-BAY",
        })
        self.db.commit()
        return result

    def _witness(self, docket, destination, bulletin, paper):
        result = stage_handoffs.attest(self.db, {
            "docket": docket, "destination": destination, "bulletin": bulletin,
            "witness": paper, "observed": 26300,
            "fitting_purpose": "backdrop", "verified_available": True,
        })
        self.db.commit()
        return result

    def _two_cloth_fixture(self):
        self._cloth("CLOTH-A", "CHECK-A")
        self._cloth("CLOTH-B", "CHECK-B")
        self._docket("DOCK-A", "CLOTH-A")
        self._docket("DOCK-B", "CLOTH-B")

    def test_planner_maximizes_shown_count_before_retention(self):
        # One tight position (fits a single crowd) plus one roomy position.
        self._position("TIGHT-1", "NORTH-BAY", 10, 90, 9)
        self._position("ROOMY-1", "SOUTH-BAY", 40, 90, 1)
        self._wind("WX-N1", "NORTH-BAY")
        self._wind("WX-S1", "SOUTH-BAY")
        self._two_cloth_fixture()
        result = batch.create_plan(self.db, {
            "plan": "BATCH-1", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A", "DOCK-B"],
        })
        self.assertEqual(result["placed_count"], 2)
        destinations = {row["docket"]: row["destination"] for row in result["reservations"]}
        self.assertEqual(len(set(destinations.values())), 2)
        self.assertIn("TIGHT-1", destinations.values())
        self.assertIn("ROOMY-1", destinations.values())

    def test_tie_on_count_chooses_higher_total_retention(self):
        # Tight high-retention point forces the split, which beats crowding the low one.
        self._position("HIGH-KEEP", "NORTH-BAY", 10, 90, 9)
        self._position("LOW-KEEP", "SOUTH-BAY", 40, 90, 1)
        self._wind("WX-N1", "NORTH-BAY")
        self._wind("WX-S1", "SOUTH-BAY")
        self._two_cloth_fixture()
        result = batch.create_plan(self.db, {
            "plan": "BATCH-RET", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A", "DOCK-B"],
        })
        self.assertEqual(result["placed_count"], 2)
        chances = {row["destination"]: row["chance"] for row in result["reservations"]}
        self.assertGreater(chances["HIGH-KEEP"], chances["LOW-KEEP"])
        # Both feasible plans place two; the kept one must be the higher retention sum.
        split_sum = result["total_retention"]
        low_only = next(
            row for row in result["reservations"] if row["destination"] == "LOW-KEEP"
        )
        self.assertGreater(split_sum, 2 * low_only["chance"])

    def test_reservation_holds_site_capacity_against_a_second_batch(self):
        self._position("SINGLE-BAY", "NORTH-BAY", 12, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._two_cloth_fixture()
        first = batch.create_plan(self.db, {
            "plan": "BATCH-A", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A"],
        })
        self.assertEqual(first["reservations"][0]["destination"], "SINGLE-BAY")
        # DOCK-B still waits; the held ten seats leave only two, so it cannot share the bay.
        second = batch.create_plan(self.db, {
            "plan": "BATCH-B", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-B"],
        })
        self.assertEqual(second["placed_count"], 0)
        self.assertEqual(second["reservations"], [])
        self.db.commit()
        seats = invoke("site-capacity", {
            "position": "SINGLE-BAY", "starts": STARTS, "ends": ENDS,
        }, "viewer", self.path)
        self.assertEqual(seats["remaining"], 2)

    def test_one_physical_cloth_cannot_be_reserved_twice_in_one_batch(self):
        # Both dockets need the same physical cloth, two roomy positions exist.
        self._position("BAY-1", "NORTH-BAY", 40, 90, 5)
        self._position("BAY-2", "SOUTH-BAY", 40, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._wind("WX-S1", "SOUTH-BAY")
        self._cloth("CLOTH-A", "CHECK-A")
        self._docket("DOCK-A", "CLOTH-A")
        self._docket("DOCK-B", "CLOTH-A")
        result = batch.create_plan(self.db, {
            "plan": "BATCH-CLOTH", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A", "DOCK-B"],
        })
        self.assertEqual(result["placed_count"], 1)
        self.assertEqual(len(result["reservations"]), 1)
        # The other docket cannot even build candidates while the cloth is reserved.
        self.db.commit()
        with self.assertRaisesRegex(BusinessError, "already reserved"):
            invoke("create-reroute-quote", {
                "quote": "STRAY", "docket": "DOCK-B", "as_of": AS_OF, "limit": 5,
            }, "operator", self.path)

    def test_retry_with_same_idempotency_key_does_not_double_reserve(self):
        self._position("IDEM-BAY", "NORTH-BAY", 30, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._two_cloth_fixture()
        self.db.commit()
        body = {"plan": "BATCH-IDEM", "as_of": AS_OF, "limit": 5,
                "dockets": ["DOCK-A", "DOCK-B"]}
        first = invoke("plan-batch", body, "operator", self.path, "retry-key-1")
        second = invoke("plan-batch", body, "operator", self.path, "retry-key-1")
        self.assertEqual(first, second)
        rows = self.db.execute(
            "SELECT COUNT(*) AS n FROM batch_reservations WHERE plan='BATCH-IDEM'"
        ).fetchone()["n"]
        self.assertEqual(rows, 2)
        # The same key with a different payload is rejected.
        with self.assertRaisesRegex(BusinessError, "different body"):
            invoke("plan-batch", {**body, "as_of": 26501}, "operator", self.path, "retry-key-1")

    def test_on_site_review_promotes_reservation_and_rejects_stale_snapshot(self):
        self._position("REVIEW-BAY", "NORTH-BAY", 30, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._two_cloth_fixture()
        planned = batch.create_plan(self.db, {
            "plan": "BATCH-REVIEW", "as_of": AS_OF, "limit": 5, "dockets": ["DOCK-A"],
        })
        destination = planned["reservations"][0]["destination"]
        self._witness("DOCK-A", destination, "WX-N1", "PAPER-A")
        confirmed = invoke("confirm-batch-reservation", {
            "plan": "BATCH-REVIEW", "docket": "DOCK-A", "signature": "SIGN-A",
            "witness": "PAPER-A", "as_of": AS_OF,
        }, "admin", self.path)
        self.assertEqual(confirmed["reservation_state"], "signed")
        self.assertEqual(confirmed["destination"], destination)
        self.db.commit()
        self.assertEqual(cloth_ledger.cloth(self.db, "CLOTH-A")["state"], "mounted")
        stored = batch.overview(self.db, {"plan": "BATCH-REVIEW"})
        self.assertEqual(stored["reservations"][0]["state"], "signed")
        # A second confirmation attempt finds no live reservation.
        with self.assertRaisesRegex(BusinessError, "No live reservation"):
            batch.confirm_reservation(self.db, {
                "plan": "BATCH-REVIEW", "docket": "DOCK-A", "signature": "SIGN-A2",
                "witness": "PAPER-A", "as_of": AS_OF,
            })
        # Viewer cannot perform the promotion.
        self.db.commit()
        with self.assertRaisesRegex(BusinessError, "Role"):
            invoke("confirm-batch-reservation", {"plan": "x"}, "viewer", self.path)

    def test_new_wind_reshuffles_unsigned_and_keeps_signed_slots(self):
        # Each bay holds only one crowd, so the two dockets must take distinct points.
        self._position("WIND-BAY", "NORTH-BAY", 12, 90, 5)
        self._position("WIND-BAY-2", "SOUTH-BAY", 12, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._wind("WX-S1", "SOUTH-BAY")
        self._two_cloth_fixture()
        planned = batch.create_plan(self.db, {
            "plan": "BATCH-WIND", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A", "DOCK-B"],
        })
        first_dest = next(
            row["destination"] for row in planned["reservations"] if row["docket"] == "DOCK-A"
        )
        first_bulletin = next(
            row["bulletin"] for row in planned["reservations"] if row["docket"] == "DOCK-A"
        )
        # Sign DOCK-A on site; its slot must survive the later reshuffle.
        self._witness("DOCK-A", first_dest, first_bulletin, "PAPER-A")
        batch.confirm_reservation(self.db, {
            "plan": "BATCH-WIND", "docket": "DOCK-A", "signature": "SIGN-A",
            "witness": "PAPER-A", "as_of": AS_OF,
        })
        sector = "NORTH-BAY" if first_dest == "WIND-BAY" else "SOUTH-BAY"
        bulletin = "WX-N2" if sector == "NORTH-BAY" else "WX-S2"
        # A strong gust exceeds the cloth's total-gust ceiling at that sector.
        wind_windows.add(self.db, {
            "bulletin": bulletin, "sector": sector, "starts": 27000, "ends": 33000,
            "observed": 26400, "direction": 90, "gust": 15, "previous_version": 1,
        })
        revised = batch.reshuffle(self.db, {
            "plan": "BATCH-WIND", "new_plan": "BATCH-WIND-2",
            "as_of": 26450, "limit": 5,
        })
        self.assertEqual(batch.plan(self.db, "BATCH-WIND")["state"], "superseded")
        self.assertEqual(revised["state"], "active")
        self.assertEqual(revised["kept_signatures"],
                         [{"docket": "DOCK-A", "destination": first_dest}])
        # DOCK-A is outside the unsigned reshuffle scope and keeps its signed slot.
        self.assertNotIn("DOCK-A", [row["docket"] for row in revised["reservations"]])
        unsigned = next(row for row in revised["reservations"] if row["docket"] == "DOCK-B")
        self.assertNotEqual(unsigned["destination"], first_dest)
        self.assertEqual(unsigned["state"], "reserved")
        # Old soft reservations were released; only the signed line stays signed.
        old_lines = {
            row["state"]: row["n"] for row in self.db.execute(
                "SELECT state,COUNT(*) AS n FROM batch_reservations "
                "WHERE plan='BATCH-WIND' GROUP BY state"
            )
        }
        self.assertEqual(old_lines, {"signed": 1, "released": 1})

    def test_concurrent_batches_never_overcommit_the_same_capacity(self):
        self._position("RACE-BAY", "NORTH-BAY", 12, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._cloth("CLOTH-A", "CHECK-A")
        self._cloth("CLOTH-B", "CHECK-B")
        self._docket("RACE-A", "CLOTH-A")
        self._docket("RACE-B", "CLOTH-B")

        def worker(spec):
            plan_code, docket = spec
            try:
                outcome = invoke("plan-batch", {
                    "plan": plan_code, "as_of": AS_OF, "limit": 5, "dockets": [docket],
                }, "operator", self.path, f"key-{plan_code}")
            except BusinessError as exc:
                return plan_code, str(exc)
            return plan_code, outcome["placed_count"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = list(pool.map(worker, (("RACE-P1", "RACE-A"), ("RACE-P2", "RACE-B"))))
        placed = sum(count for _plan, count in answers if isinstance(count, int))
        self.assertEqual(placed, 1)
        self.db.commit()
        held = self.db.execute(
            "SELECT COUNT(*) AS n FROM batch_reservations WHERE state='reserved'"
        ).fetchone()["n"]
        self.assertEqual(held, 1)

    def test_cancelling_a_waiting_display_releases_its_reservation(self):
        self._position("CANCEL-BAY", "NORTH-BAY", 30, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._two_cloth_fixture()
        planned = batch.create_plan(self.db, {
            "plan": "BATCH-CANCEL", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A", "DOCK-B"],
        })
        target = planned["reservations"][0]["destination"]
        self.db.commit()
        seats_before = invoke("site-capacity", {
            "position": target, "starts": STARTS, "ends": ENDS,
        }, "viewer", self.path)["remaining"]
        stage_handoffs.revoke_waiting(self.db, {
            "docket": "DOCK-A", "reference": "CANCEL-REF",
        })
        self.db.commit()
        line = next(r for r in planned["reservations"] if r["docket"] == "DOCK-A")
        self.db.execute("SELECT 1")
        state = self.db.execute(
            "SELECT state FROM batch_reservations WHERE id=?", (line["id"],),
        ).fetchone()["state"]
        self.assertEqual(state, "released")
        seats_after = invoke("site-capacity", {
            "position": target, "starts": STARTS, "ends": ENDS,
        }, "viewer", self.path)["remaining"]
        self.assertGreater(seats_after, seats_before)

    def test_reshuffle_can_run_again_on_the_new_active_plan(self):
        self._position("RE-BAY-1", "NORTH-BAY", 12, 90, 5)
        self._position("RE-BAY-2", "SOUTH-BAY", 12, 90, 5)
        self._wind("WX-N1", "NORTH-BAY")
        self._wind("WX-S1", "SOUTH-BAY")
        self._two_cloth_fixture()
        batch.create_plan(self.db, {
            "plan": "RE-1", "as_of": AS_OF, "limit": 5,
            "dockets": ["DOCK-A", "DOCK-B"],
        })
        self.db.commit()
        wind_windows.add(self.db, {
            "bulletin": "WX-N2", "sector": "NORTH-BAY", "starts": 27000, "ends": 33000,
            "observed": 26400, "direction": 90, "gust": 15, "previous_version": 1,
        })
        self.db.commit()
        second = batch.reshuffle(self.db, {
            "plan": "RE-1", "new_plan": "RE-2", "as_of": 26450, "limit": 5,
        })
        # A still-stronger gust at the other sector drives a second unsigned pass.
        wind_windows.add(self.db, {
            "bulletin": "WX-S2", "sector": "SOUTH-BAY", "starts": 27000, "ends": 33000,
            "observed": 26600, "direction": 90, "gust": 16, "previous_version": 1,
        })
        self.db.commit()
        third = batch.reshuffle(self.db, {
            "plan": "RE-2", "new_plan": "RE-3", "as_of": 26650, "limit": 5,
        })
        self.assertEqual(batch.plan(self.db, "RE-2")["state"], "superseded")
        self.assertEqual(third["state"], "active")
        self.assertEqual(third["origin_plan"], "RE-2")
        # Neither sector can hold the cloth now, so the unsigned docket cannot be placed.
        self.assertEqual(third["placed_count"], 0)
