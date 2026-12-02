#!/usr/bin/env python3
"""fire_cabinet.py -- 消防隔柜分柜与签收事务入口.

This is the cabinet-side entry point for the "消防隔柜" workflow.  It does not
replace ``verify.py``: a case first uses the ordinary evidence-review entry
point to attribute each bare piece to a signed edition and actual cut range.
This command then cross-checks that result with the library handover list and
the placement result, solves the slot/zone/lining constraints, and records
recoverable signing receipts.

Typical flow:

    python3 verify.py --issuance out/fire_demo/issuance \\
        --sheet out/fire_demo/baseline/sheet.json \\
        --out out/fire_demo/review_baseline

    python3 fire_cabinet.py plan --case out/fire_demo/cases/baseline_case.json \\
        --out out/fire_demo/plans/baseline_plan.json

    python3 fire_cabinet.py submit --case out/fire_demo/cases/baseline_case.json \\
        --store-dir out/fire_demo/vault_baseline --strategy eager \\
        --sign-seed-hex <64-hex-demo-seed>

    python3 fire_cabinet.py readback --store-dir out/fire_demo/vault_baseline \\
        --work-order WO-FIRE-BASE-001

    # Resending the same work order replays the old confirmed receipt and
    # never moves a piece or creates a second receipt.
    python3 fire_cabinet.py submit --case ... --store-dir ...

    python3 fire_cabinet.py recover --store-dir ... \\
        --inventory out/fire_demo/inventory_baseline.json \\
        --out out/fire_demo/recovered_baseline.json
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from platedoc import firevault, layout
from platedoc.iohelp import load_json, save_json, ensure_dir


def resolve_case_path(case, key, base_dir):
    value = case.get(key)
    if not value:
        return None
    if os.path.isabs(value):
        return value
    return os.path.join(base_dir, value)


def load_case(path):
    case = load_json(path)
    case["_case_path"] = os.path.abspath(path)
    case["_base_dir"] = os.path.dirname(case["_case_path"])
    return case


def build_gate(case):
    base = case["_base_dir"]
    review_path = resolve_case_path(case, "review_report", base)
    handover_path = resolve_case_path(case, "handover", base)
    placement_path = resolve_case_path(case, "placement", base)
    sheet_path = resolve_case_path(case, "sheet", base)
    issuance_path = resolve_case_path(case, "issuance", base)

    review = load_json(review_path) if review_path else {}
    handover = load_json(handover_path) if handover_path else {}
    placement = load_json(placement_path) if placement_path else None
    sheet = load_json(sheet_path) if sheet_path else None
    sheet_dir = os.path.dirname(sheet_path) if sheet_path else base

    manifest_valid = True
    if issuance_path and os.path.isdir(issuance_path):
        try:
            manifest = load_json(os.path.join(issuance_path,
                                             "edition_manifest.json"))
            sig = open(os.path.join(issuance_path,
                                    "edition_manifest.sig"),
                       encoding="utf-8").read().strip()
            manifest_valid = layout.verify_manifest(manifest, sig)
        except (OSError, KeyError, json.JSONDecodeError):
            manifest_valid = False

    return firevault.evaluate_work_order(
        case, review, handover, placement=placement, sheet=sheet,
        sheet_dir=sheet_dir, manifest_valid=manifest_valid)


def load_case_inventory(case):
    path = resolve_case_path(case, "inventory", case["_base_dir"])
    if not path:
        raise SystemExit("case must declare an inventory JSON path")
    return load_json(path), path


def signer_from_seed(seed_hex):
    if not seed_hex:
        return None
    seed = bytes.fromhex(seed_hex)
    if len(seed) != 32:
        raise SystemExit("--sign-seed-hex must encode exactly 32 bytes")
    _seed, pub = firevault.ed25519.keygen(seed)
    return seed, pub.hex()


def print_result(obj):
    print("RESULT_JSON " + json.dumps(obj, ensure_ascii=False, sort_keys=True))


def cmd_evaluate(args):
    case = load_case(args.case)
    gate = build_gate(case)
    out = args.out or os.path.join(os.path.dirname(case["_case_path"]),
                                   "gate.json")
    ensure_dir(os.path.dirname(os.path.abspath(out)))
    save_json(out, gate)
    print("核验闸门 / gate: %s -> %s" % (gate["work_order_id"], gate["status"]))
    print("  accepted: %d | held: %d" % (len(gate["accepted"]),
                                        len(gate["held"])))
    for h in gate["held"]:
        print("  HOLD %s [%s] %s" % (h.get("piece_id"), h["reason_code"],
                                     h["reason"]))
    return 0 if gate["status"] == "ready" else 2


def cmd_plan(args):
    case = load_case(args.case)
    gate = build_gate(case)
    gate_out = args.gate_out or os.path.join(
        os.path.dirname(args.out or case["_case_path"]), "gate.json") \
        if args.out else None
    if gate_out:
        save_json(gate_out, gate)
    if gate["status"] != "ready":
        print("PLAN BLOCKED: work order remains on verification bench")
        for h in gate["held"]:
            print("  HOLD %s [%s] %s" % (h.get("piece_id"), h["reason_code"],
                                         h["reason"]))
        return 2

    inventory, _ = load_case_inventory(case)
    occupancy = None
    reservations = None
    state_version = 0
    if args.store_dir:
        vault = firevault.FileVault(args.store_dir, inventory,
                                    operator=case.get("operator", "库管"))
        occupancy = vault.ledger.occupancy
        reservations = vault.ledger.reservations
        state_version = vault.ledger.state_version
    try:
        plan = firevault.plan_for_gate(
            gate, inventory, occupancy=occupancy, reservations=reservations,
            state_version=state_version,
            strategy=args.strategy or firevault.STRATEGY_ISOLATED)
    except firevault.NoFeasiblePlan as exc:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        ensure_dir(out_dir)
        diag_path = os.path.join(out_dir, "no_plan_diagnostics.json")
        save_json(diag_path, exc.diagnostics)
        print("NO FEASIBLE PLAN:", exc)
        for sc in exc.diagnostics.get("series_conflicts", []):
            print("  series conflict:", sc)
        print("  diagnostics:", diag_path)
        return 3
    save_json(args.out, plan)
    print("分柜方案 / plan: %s (%s)" % (plan["plan_id"], plan["strategy"]))
    for a in plan["assignments"]:
        print("  %-12s %-14s -> %s / %s [%s]"
              % (a["piece_id"], a["series_id"], a["slot_id"],
                 a["box_id"], a["zone_id"]))
    print("  saved:", args.out)
    return 0


def cmd_submit(args):
    case = load_case(args.case)
    gate = build_gate(case)
    ensure_dir(args.store_dir)
    if gate["status"] != "ready":
        blocked_path = os.path.join(args.store_dir, "blocked_gate.json")
        save_json(blocked_path, gate)
        print("SUBMIT BLOCKED: pieces remain on verification bench")
        for h in gate["held"]:
            print("  HOLD %s [%s] %s" % (h.get("piece_id"), h["reason_code"],
                                         h["reason"]))
        return 2

    inventory, _ = load_case_inventory(case)
    vault = firevault.FileVault(args.store_dir, inventory,
                                operator=case.get("operator", "库管"))
    signer = signer_from_seed(args.sign_seed_hex)
    try:
        receipt, replayed, _plan = vault.submit(
            gate, strategy=args.strategy, signer=signer,
            ttl_seconds=args.ttl_seconds)
    except firevault.NoFeasiblePlan as exc:
        save_json(os.path.join(args.store_dir, "no_plan_diagnostics.json"),
                  exc.diagnostics)
        print("NO FEASIBLE PLAN:", exc)
        return 3
    except firevault.FireVaultError as exc:
        print("TRANSACTION FAILED:", exc)
        return 4

    if args.receipt_out:
        save_json(args.receipt_out, receipt)
    result = {
        "ok": True,
        "replayed_existing_receipt": bool(replayed),
        "work_order_id": receipt["work_order_id"],
        "receipt_id": receipt["receipt_id"],
        "strategy": receipt["strategy"],
        "signature_valid": firevault.verify_receipt(receipt),
        "assignments": [{"piece_id": a["piece_id"], "slot_id": a["slot_id"],
                         "box_id": a["box_id"], "zone_id": a["zone_id"]}
                        for a in receipt["assignments"]],
        "store_dir": args.store_dir,
    }
    print("签收完成 / signing receipt %s (%s)"
          % (receipt["receipt_id"],
             "old receipt replayed" if replayed else "new confirmed"))
    for a in receipt["assignments"]:
        print("  %-12s -> %s (%s/%s)"
              % (a["piece_id"], a["slot_id"], a["box_id"], a["zone_id"]))
    print_result(result)
    return 0


def cmd_reserve(args):
    case = load_case(args.case)
    gate = build_gate(case)
    if gate["status"] != "ready":
        print("RESERVE BLOCKED by gate")
        return 2
    inventory, _ = load_case_inventory(case)
    vault = firevault.FileVault(args.store_dir, inventory,
                                operator=case.get("operator", "库管"))
    try:
        reservation, plan = vault.reserve(gate, ttl_seconds=args.ttl_seconds)
    except firevault.NoFeasiblePlan as exc:
        ensure_dir(args.store_dir)
        save_json(os.path.join(args.store_dir, "no_plan_diagnostics.json"),
                  exc.diagnostics)
        print("NO FEASIBLE PLAN:", exc)
        return 3
    out = args.out or os.path.join(args.store_dir,
                                   "reservation_%s.json"
                                   % reservation["reservation_id"])
    save_json(out, reservation)
    print("已短暂占格 / reserved %s until %s"
          % (reservation["reservation_id"], reservation["expires_at"]))
    print_result({"ok": True, "reservation_id": reservation["reservation_id"],
                  "slot_ids": reservation["slot_ids"], "out": out})
    return 0


def cmd_confirm(args):
    case = load_case(args.case) if args.case else None
    gate = build_gate(case) if case else None
    inventory = None
    if args.inventory:
        inventory = load_json(args.inventory)
    elif case:
        inventory, _ = load_case_inventory(case)
    if inventory is None:
        print("--inventory or --case required for confirmation reconciliation")
        return 2
    vault = firevault.FileVault(args.store_dir, inventory,
                                operator=case.get("operator", "库管") if case else "库管")
    signer = signer_from_seed(args.sign_seed_hex)
    try:
        receipt = vault.confirm(args.reservation_id, gate=gate, signer=signer)
    except firevault.FireVaultError as exc:
        print("CONFIRM FAILED:", exc)
        return 4
    if args.receipt_out:
        save_json(args.receipt_out, receipt)
    print("预约转签收 / confirmed %s" % receipt["receipt_id"])
    print_result({"ok": True, "receipt_id": receipt["receipt_id"],
                  "signature_valid": firevault.verify_receipt(receipt)})
    return 0


def cmd_release(args):
    if not args.inventory:
        print("--inventory required")
        return 2
    vault = firevault.FileVault(args.store_dir, load_json(args.inventory))
    res = vault.release(args.reservation_id, reason=args.reason)
    print("released", res["reservation_id"], res["slot_ids"])
    return 0


def cmd_readback(args):
    receipts = firevault.read_jsonl(
        os.path.join(args.store_dir, "signing_receipts.jsonl"))
    matches = [r for r in receipts if r.get("work_order_id") == args.work_order]
    if not matches:
        print("NO CONFIRMED RECEIPT for work order %s" % args.work_order)
        return 1
    receipt = matches[-1]
    valid = firevault.verify_receipt(receipt)
    print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
    print("READBACK work_order=%s receipt=%s hash/signature_valid=%s"
          % (args.work_order, receipt["receipt_id"], valid))
    return 0 if valid else 5


def cmd_recover(args):
    inventory = load_json(args.inventory)
    vault = firevault.FileVault(args.store_dir, inventory)
    report = vault.recover()
    save_json(args.out, report)
    print("从签收单恢复 / recovered %d receipts -> %s"
          % (report["receipts_read"], args.out))
    print("signature valid:", report["receipt_signatures_valid"])
    print("occupancy:", json.dumps(report["rebuilt_occupancy"],
                                   ensure_ascii=False, sort_keys=True))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="消防隔柜分柜与签收事务入口")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("evaluate", help="Run verification/handover/placement gate")
    p.add_argument("--case", required=True)
    p.add_argument("--out")
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("plan", help="Solve one batch plan without mutation")
    p.add_argument("--case", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--gate-out")
    p.add_argument("--store-dir")
    p.add_argument("--strategy", default=firevault.STRATEGY_ISOLATED,
                   choices=[firevault.STRATEGY_ISOLATED,
                            firevault.STRATEGY_EAGER])
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("submit", help="Gate, plan and confirm a whole work order")
    p.add_argument("--case", required=True)
    p.add_argument("--store-dir", required=True)
    p.add_argument("--strategy", default=firevault.STRATEGY_ISOLATED,
                   choices=[firevault.STRATEGY_ISOLATED,
                            firevault.STRATEGY_EAGER])
    p.add_argument("--ttl-seconds", type=int, default=300)
    p.add_argument("--sign-seed-hex")
    p.add_argument("--receipt-out")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("reserve", help="Eagerly reserve the planned slots")
    p.add_argument("--case", required=True)
    p.add_argument("--store-dir", required=True)
    p.add_argument("--ttl-seconds", type=int, default=300)
    p.add_argument("--out")
    p.set_defaults(func=cmd_reserve)

    p = sub.add_parser("confirm", help="Convert a reservation to a receipt")
    p.add_argument("--store-dir", required=True)
    p.add_argument("--reservation-id", required=True)
    p.add_argument("--case")
    p.add_argument("--inventory")
    p.add_argument("--sign-seed-hex")
    p.add_argument("--receipt-out")
    p.set_defaults(func=cmd_confirm)

    p = sub.add_parser("release", help="Release an unused reservation")
    p.add_argument("--store-dir", required=True)
    p.add_argument("--reservation-id", required=True)
    p.add_argument("--inventory", required=True)
    p.add_argument("--reason", default="released")
    p.set_defaults(func=cmd_release)

    p = sub.add_parser("readback", help="Read the latest confirmed receipt")
    p.add_argument("--store-dir", required=True)
    p.add_argument("--work-order", required=True)
    p.set_defaults(func=cmd_readback)

    p = sub.add_parser("recover", help="Rebuild occupancy from receipt JSONL")
    p.add_argument("--store-dir", required=True)
    p.add_argument("--inventory", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_recover)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
