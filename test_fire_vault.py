#!/usr/bin/env python3
"""Self-checking tests for the fire-separated cabinet workflow.

Run:

    python3 test_fire_vault.py

The end-to-end image/verification demonstration is ``python3 fire_demo.py``.
These tests focus on the cabinet gate, solver, transaction and recovery rules
using small in-memory/temporary fixtures.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from platedoc import firevault as fv

FAILED = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print("[%s] %s %s" % (status, name, detail))
    if not cond:
        FAILED.append(name)


def inventory():
    return {
        "format": fv.SCHEMA_INVENTORY,
        "inventory_version": 7,
        "custodian": "test custodian",
        "zone_availability": {
            "ZONE_W": {"name": "West", "available": True},
            "ZONE_E": {"name": "East", "available": True},
        },
        "boxes": [
            {"box_id": "BOX_W", "name": "West box", "zone_id": "ZONE_W",
             "inspected": True, "status": "open",
             "linings": ["LIN-STD", "LIN-W-DAMP"],
             "slots": [
                 {"slot_id": "W-1", "capacity_mm": [120, 120]},
                 {"slot_id": "W-2", "capacity_mm": [120, 120]},
             ]},
            {"box_id": "BOX_E", "name": "East box", "zone_id": "ZONE_E",
             "inspected": True, "status": "open",
             "linings": ["LIN-STD", "LIN-E-DAMP"],
             "slots": [{"slot_id": "E-1", "capacity_mm": [120, 120]}]},
        ],
    }


def item(pid, series="SER-1", **kw):
    base = {"piece_id": pid, "protected_item_id": "PI-" + pid,
            "series_id": series, "dimensions_mm": [100, 100],
            "required_lining_ids": ["LIN-STD"]}
    base.update(kw)
    return base


def gate(wo, items):
    return {"format": fv.SCHEMA_GATE, "work_order_id": wo,
            "status": "ready", "accepted": items, "held": [],
            "request_sha256": fv.hash_obj({"wo": wo, "items": items})}


def assignment_map(assignments):
    return {a["piece_id"]: a for a in assignments}


def test_baseline_separation():
    inv = inventory()
    items = [item("a"), item("b")]
    assignments, diag = fv.solve_assignment(items, inv)
    check("baseline solver returns plan", assignments is not None, str(diag))
    am = assignment_map(assignments or [])
    check("same series uses West then East",
          am.get("a", {}).get("slot_id") == "W-1"
          and am.get("b", {}).get("slot_id") == "E-1",
          json.dumps(am, ensure_ascii=False))
    check("same series zones differ",
          am["a"]["zone_id"] != am["b"]["zone_id"])
    check("every assignment carries lining",
          all(a["lining_id"] for a in assignments))


def test_lining_and_permission_conflict():
    inv = inventory()
    items = [
        item("a", allowed_box_ids=["BOX_W"]),
        item("b", required_lining_ids=["LIN-W-DAMP"]),
    ]
    assignments, diag = fv.solve_assignment(items, inv)
    check("West-only lining/permission batch has no plan",
          assignments is None)
    codes = diag["reason_codes"]
    check("diagnostic names series separation impossible",
          "same_series_zone_separation_impossible" in codes, str(codes))
    sc = diag["series_conflicts"][0]
    check("both pieces are restricted to West zone",
          sc["allowed_zones"]["a"] == ["ZONE_W"]
          and sc["allowed_zones"]["b"] == ["ZONE_W"],
          json.dumps(sc, ensure_ascii=False))

    # The same lining requirement alone is satisfiable when the other piece
    # can take East.
    ok_items = [
        item("a", required_lining_ids=["LIN-W-DAMP"]),
        item("b"),
    ]
    ok, _ = fv.solve_assignment(ok_items, inv)
    check("West lining piece can coexist with unrestricted backup in East",
          ok is not None and assignment_map(ok)["a"]["slot_id"] == "W-1"
          and assignment_map(ok)["b"]["slot_id"] == "E-1")


def test_east_closed():
    inv = inventory()
    inv["zone_availability"]["ZONE_E"]["available"] = False
    inv["boxes"][1]["status"] = "closed"
    assignments, diag = fv.solve_assignment(
        [item("a"), item("b")], inv)
    check("closing East rejects original same-series pair",
          assignments is None
          and "same_series_zone_separation_impossible"
          in diag["reason_codes"])


def test_slot_uniqueness_and_occupancy():
    inv = inventory()
    occupancy = {"W-1": {"receipt_id": "RCV-OLD", "work_order_id": "WO-OLD"}}
    assignments, diag = fv.solve_assignment([item("a"), item("b")], inv,
                                            occupancy=occupancy)
    am = assignment_map(assignments or [])
    check("confirmed occupancy is skipped",
          am["a"]["slot_id"] == "W-2" and am["b"]["slot_id"] == "E-1",
          json.dumps(am, ensure_ascii=False))

    # Two unrelated items that can only use the single East slot cannot share
    # a cell: each piece occupies exactly one slot.
    east_only = [item("a", series="SER-EAST-A", allowed_box_ids=["BOX_E"]),
                 item("b", series="SER-EAST-B", allowed_box_ids=["BOX_E"])]
    assignments, diag = fv.solve_assignment(east_only, inv)
    check("unique slot constraint yields no duplicate cell",
          assignments is None
          and "no_unique_slot_assignment" in diag["reason_codes"],
          str(diag["reason_codes"]))


def test_dimension_fit_and_lining_missing():
    inv = inventory()
    # Every West/East cell is too small for the 100x100 mm piece.
    for box in inv["boxes"]:
        for slot in box["slots"]:
            slot["capacity_mm"] = [10, 10]
    assignments, _ = fv.solve_assignment(
        [item("a", dimensions_mm=[100, 100])], inv)
    check("oversized piece cannot use too-small slot",
          assignments is None)
    inv2 = inventory()
    assignments, _ = fv.solve_assignment(
        [item("a", required_lining_ids=["LIN-MISSING"])], inv2)
    check("missing matching lining rejects box", assignments is None)


def test_gate_accepts_signed_placement():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "piece.png")
        with open(p, "wb") as f:
            f.write(b"bare-pixel-bytes")
        h = fv.file_sha256(p)
        review = {
            "issuance": "iss",
            "summary": {"manifest_signature_valid": True},
            "pieces": [{
                "piece_id": "p1", "verdict": "attributed",
                "attribution": [{"comp": 0, "edition": 1}],
                "original_range": [0, 0, 20, 20], "size": [20, 20],
                "source_sha256": h,
            }],
        }
        placement = {"format": fv.SCHEMA_PLACEMENT, "findings": [{
            "piece_id": "p1", "object_sha256": h,
            "dimensions_mm": [10, 10],
            "required_lining_id": "LIN-STD",
            "repair_labels": [],
        }]}
        fv.sign_placement(placement, b"0" * 32)
        handover = {"protected_items": [{
            "protected_item_id": "PI-1", "piece_ids": ["p1"],
            "series_id": "SER-1",
            "declared_source": {"comp": 0, "edition": 1}}]}
        sheet = {"pieces": [{"id": "p1", "png": "piece.png"}]}
        g = fv.evaluate_work_order({"work_order_id": "WO-GATE"}, review,
                                  handover, placement, sheet=sheet,
                                  sheet_dir=d)
        check("gate accepts verified+handover+signed placement",
              g["status"] == "ready" and len(g["accepted"]) == 1,
              json.dumps(g["held"], ensure_ascii=False))
        check("placement signature verified",
              g["placement_signature_valid"] is True)
        check("gate derives dimensions from placement",
              g["accepted"][0]["dimensions_mm"] == [10, 10])


def test_gate_hold_categories():
    with tempfile.TemporaryDirectory() as d:
        # Missing file.
        g_missing = fv.evaluate_work_order(
            {"work_order_id": "WO-MISSING"},
            {"summary": {"manifest_signature_valid": True}, "pieces": []},
            {"protected_items": [{"protected_item_id": "PI-M",
                                   "piece_ids": ["missing"],
                                   "series_id": "S",
                                   "declared_source": {"comp": 0,
                                                       "edition": 0}}]},
            sheet={"pieces": [{"id": "missing", "png": "nope.png"}]},
            sheet_dir=d)
        check("missing piece held",
              any(h["reason_code"] == fv.MISSING_PIECE
                  for h in g_missing["held"]))

        # Unclear source.
        p = os.path.join(d, "unclear.png")
        with open(p, "wb") as f:
            f.write(b"x")
        h = fv.file_sha256(p)
        review = {"summary": {"manifest_signature_valid": True}, "pieces": [{
            "piece_id": "u", "verdict": "undecidable",
            "needs_another_sample": True, "source_sha256": h}]}
        handover = {"protected_items": [{"protected_item_id": "PI-U",
                                          "piece_ids": ["u"], "series_id": "S",
                                          "declared_source": {"comp": 0,
                                                              "edition": 0}}]}
        g_unclear = fv.evaluate_work_order(
            {"work_order_id": "WO-U"}, review, handover,
            sheet={"pieces": [{"id": "u", "png": "unclear.png"}]},
            sheet_dir=d)
        check("unclear source held without guessing",
              any(h["reason_code"] == fv.SOURCE_UNRESOLVED
                  for h in g_unclear["held"]))

        # Declaration mismatch.
        p2 = os.path.join(d, "ok.png")
        with open(p2, "wb") as f:
            f.write(b"ok")
        h2 = fv.file_sha256(p2)
        review2 = {"summary": {"manifest_signature_valid": True}, "pieces": [{
            "piece_id": "ok", "verdict": "attributed",
            "attribution": [{"comp": 0, "edition": 0}],
            "original_range": [0, 0, 1, 1], "size": [1, 1],
            "source_sha256": h2}]}
        placement2 = {"findings": [{"piece_id": "ok", "object_sha256": h2,
                                    "dimensions_mm": [1, 1],
                                    "required_lining_id": "LIN-STD"}]}
        handover2 = {"protected_items": [{"protected_item_id": "PI-O",
                                           "piece_ids": ["ok"],
                                           "series_id": "S",
                                           "declared_source": {"comp": 1,
                                                               "edition": 0}}]}
        g_conflict = fv.evaluate_work_order(
            {"work_order_id": "WO-C"}, review2, handover2, placement2,
            sheet={"pieces": [{"id": "ok", "png": "ok.png"}]}, sheet_dir=d)
        check("backup declaration conflict held",
              any(h["reason_code"] == fv.DECLARATION_CONFLICT
                  for h in g_conflict["held"]))


def test_stale_verification_after_recut():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "piece.png")
        with open(p, "wb") as f:
            f.write(b"verified-bytes")
        old_hash = fv.file_sha256(p)
        review = {"summary": {"manifest_signature_valid": True}, "pieces": [{
            "piece_id": "p1", "verdict": "attributed",
            "attribution": [{"comp": 0, "edition": 0}],
            "original_range": [0, 0, 1, 1], "size": [1, 1],
            "source_sha256": old_hash}]}
        placement = {"findings": [{"piece_id": "p1", "object_sha256": old_hash,
                                    "dimensions_mm": [1, 1],
                                    "required_lining_id": "LIN-STD"}]}
        handover = {"protected_items": [{"protected_item_id": "PI-1",
                                          "piece_ids": ["p1"],
                                          "series_id": "S",
                                          "declared_source": {"comp": 0,
                                                              "edition": 0}}]}
        sheet = {"pieces": [{"id": "p1", "png": "piece.png"}]}
        gate = fv.evaluate_work_order(
            {"work_order_id": "WO-STALE"}, review, handover, placement,
            sheet=sheet, sheet_dir=d)
        check("pre-recut object is gate-ready", gate["status"] == "ready")

        # The physical object is flipped/recut after this verification; the
        # old signed result must not be reused for cabinet admission.
        with open(p, "wb") as f:
            f.write(b"recut-bytes")
        stale_gate = fv.evaluate_work_order(
            {"work_order_id": "WO-STALE"}, review, handover, placement,
            sheet=sheet, sheet_dir=d)
        check("changed physical object is held for ordinary re-verification",
              any(h["reason_code"] == fv.VERIFICATION_STALE
                  for h in stale_gate["held"]))


def test_inventory_change_between_plan_and_commit():
    inv = inventory()
    led = fv.VaultLedger(inv)
    g = gate("WO-WAREHOUSE-CHANGE", [item("a"), item("b")])
    plan = led.plan(g)
    check("isolated plan initially targets W-1/E-1",
          [a["slot_id"] for a in plan["assignments"]] == ["W-1", "E-1"])

    # Another warehouse operation closes the West box after the snapshot.
    led.inventory["boxes"][0]["status"] = "closed"
    led.norm = fv.normalize_inventory(led.inventory)
    try:
        led.commit_isolated(plan, g)
        check("stale isolated plan reconciles against changed box", False)
    except fv.ReconcileConflict as exc:
        check("stale isolated plan reconciles against changed box",
              any(c["slot_id"] == "W-1" for c in exc.conflicts))
    check("failed reconcile created no receipt",
          "WO-WAREHOUSE-CHANGE" not in led.work_orders)
    try:
        led.plan(g)
        check("recompute after West closure finds no same-series split", False)
    except fv.NoFeasiblePlan as exc:
        check("recompute after West closure reports separation impossible",
              "same_series_zone_separation_impossible" in
              exc.diagnostics["reason_codes"])


def test_ledger_idempotency_and_recovery():
    inv = inventory()
    led = fv.VaultLedger(inv, operator="tester")
    g = gate("WO-1", [item("a"), item("b")])
    plan = led.plan(g)
    receipt, replayed = led.commit_isolated(plan, g,
                                            signer=(bytes(range(32)), None))
    check("first isolated commit is new", replayed is False
          and receipt["status"] == "confirmed")
    check("receipt signature/hash valid", fv.verify_receipt(receipt))
    receipt2, replayed2 = led.commit_isolated(plan, g)
    check("same work order/request replays old receipt",
          replayed2 is True and receipt2["receipt_id"] == receipt["receipt_id"])
    check("only one confirmed work order", len(led.receipts) == 1)

    rebuilt = fv.VaultLedger(inv, receipts=[receipt])
    check("occupancy recovered from receipt",
          rebuilt.occupancy["W-1"]["work_order_id"] == "WO-1"
          and rebuilt.occupancy["E-1"]["work_order_id"] == "WO-1")
    check("readback returns receipt",
          led.readback("WO-1")["receipt_id"] == receipt["receipt_id"])


def test_same_slot_race_and_recompute():
    inv = inventory()
    led = fv.VaultLedger(inv)
    gc = gate("RACE-C", [item("c", series="SC", allowed_box_ids=["BOX_W"])])
    gd = gate("RACE-D", [item("d", series="SD", allowed_box_ids=["BOX_W"])])
    pc = led.plan(gc)
    pd = led.plan(gd)
    check("two plans independently demand same W-1",
          pc["assignments"][0]["slot_id"] == "W-1"
          and pd["assignments"][0]["slot_id"] == "W-1")
    rc, _ = led.commit_isolated(pc, gc)
    try:
        led.commit_isolated(pd, gd)
        check("second same-slot commit conflicts", False)
    except fv.ReconcileConflict as exc:
        check("second same-slot commit conflicts",
              exc.conflicts[0]["slot_id"] == "W-1")
    retry = led.plan(gd)
    rd, _ = led.commit_isolated(retry, gd)
    check("loser recomputes to W-2",
          rd["assignments"][0]["slot_id"] == "W-2"
          and rc["assignments"][0]["slot_id"] == "W-1")
    rebuilt = fv.VaultLedger(inv, receipts=led.receipts)
    check("race outcomes recover from receipts",
          set(rebuilt.occupancy) >= {"W-1", "W-2"})


def test_eager_reservation_lifecycle():
    inv = inventory()
    led = fv.VaultLedger(inv)
    g = gate("WO-EAGER", [item("a"), item("b")])
    plan = led.plan(g, strategy=fv.STRATEGY_EAGER)
    res = led.reserve(plan, ttl_seconds=60)
    check("reservation holds W-1/E-1",
          set(res["slot_ids"]) == {"W-1", "E-1"})

    # A second transaction naming the already-reserved W-1 cell must fail at
    # reconciliation even if it carries its own plan id.
    conflicting_plan = {
        "plan_id": "PLAN-CONFLICT", "work_order_id": "WO-EAGER-2",
        "request_sha256": g["request_sha256"],
        "assignments": [{
            "piece_id": "c", "slot_id": "W-1", "box_id": "BOX_W",
            "zone_id": "ZONE_W", "slot_fingerprint":
                plan["assignments"][0]["slot_fingerprint"]}],
    }
    try:
        led.reserve(conflicting_plan)
        check("concurrent reservation of held slot rejected", False)
    except fv.SlotConflict:
        check("concurrent reservation of held slot rejected", True)
    check("failed conflicting reserve created no reservation",
          len(led.reservations) == 1)

    receipt = led.confirm_reservation(res["reservation_id"], gate=g,
                                      signer=(bytes([1]) * 32, None))
    check("reservation converts to signed receipt",
          receipt["strategy"] == fv.STRATEGY_EAGER
          and fv.verify_receipt(receipt))
    check("reservation cleared after confirm",
          res["reservation_id"] not in led.reservations)
    check("confirmed cells are occupied",
          led.occupancy["W-1"]["work_order_id"] == "WO-EAGER"
          and led.occupancy["E-1"]["work_order_id"] == "WO-EAGER")

    # A released attempt leaves no occupancy for the next case.
    led2 = fv.VaultLedger(inv)
    g_release = gate("WO-RELEASE", [item("r", allowed_box_ids=["BOX_W"])])
    p_release = led2.plan(g_release)
    r_release = led2.reserve(p_release)
    check("release candidate initially targets W-1",
          r_release["slot_ids"] == ["W-1"])
    led2.release_reservation(r_release["reservation_id"],
                             reason="test abort")
    check("released reservation does not occupy slot",
          "W-1" not in led2.occupancy and not led2.reservations)
    next_g = gate("WO-NEXT", [item("next", allowed_box_ids=["BOX_W"])])
    next_plan = led2.plan(next_g)
    check("next case can use W-1 after failed/released attempt",
          next_plan["assignments"][0]["slot_id"] == "W-1")


def test_file_vault_jsonl_recovery(tmp=None):
    with tempfile.TemporaryDirectory() as d:
        inv = inventory()
        vault = fv.FileVault(os.path.join(d, "store"), inv, operator="file")
        g = gate("WO-FILE", [item("a"), item("b")])
        receipt, replayed, _plan = vault.submit(g, strategy=fv.STRATEGY_ISOLATED,
                                                 signer=(bytes([9]) * 32, None))
        check("FileVault submits and persists", not replayed
              and os.path.exists(vault.receipts_path))
        vault2 = fv.FileVault(os.path.join(d, "store"), inv)
        existing = vault2.readback("WO-FILE")
        check("FileVault reopens receipt from JSONL",
              existing and existing["receipt_id"] == receipt["receipt_id"])
        receipt2, replay2, _ = vault2.submit(g)
        check("FileVault duplicate resend is idempotent",
              replay2 and receipt2["receipt_id"] == receipt["receipt_id"])
        report = vault2.recover()
        check("FileVault.recover rebuilds occupancy",
              report["receipts_read"] == 1
              and all(report["receipt_signatures_valid"])
              and report["rebuilt_occupancy"]["W-1"]["work_order_id"] == "WO-FILE")


def test_file_vault_reservation_survives_reopen():
    with tempfile.TemporaryDirectory() as d:
        inv = inventory()
        store = os.path.join(d, "store")
        g = gate("WO-RSV-FILE", [item("a"), item("b")])
        vault1 = fv.FileVault(store, inv)
        reservation, _plan = vault1.reserve(g, ttl_seconds=300)
        rid = reservation["reservation_id"]

        # A separate CLI process would construct a fresh FileVault; the
        # tentative hold must be restored from vault_state.json.
        vault2 = fv.FileVault(store, inv)
        check("active reservation restored across FileVault reopen",
              rid in vault2.ledger.reservations
              and set(vault2.ledger.reservations[rid]["slot_ids"])
              == {"W-1", "E-1"})
        receipt = vault2.confirm(rid, gate=g,
                                   signer=(bytes([7]) * 32, None))
        check("restored reservation can be confirmed",
              receipt["receipt_id"] and fv.verify_receipt(receipt))
        vault3 = fv.FileVault(store, inv)
        check("confirmed receipt is readable after confirm process exits",
              vault3.readback("WO-RSV-FILE")["receipt_id"]
              == receipt["receipt_id"])


def main():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for t in tests:
        print("\n=== %s ===" % t.__name__)
        t()
    print("\n" + "=" * 64)
    if FAILED:
        print("FIRE VAULT TESTS FAILED: %d -> %s" % (len(FAILED), FAILED))
        return 1
    print("ALL FIRE VAULT TESTS PASSED (%d groups)" % len(tests))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
