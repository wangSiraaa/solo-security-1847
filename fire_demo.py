#!/usr/bin/env python3
"""fire_demo.py -- end-to-end demonstration of the fire-separated cabinet layer.

It reuses the ordinary PlateDoc entry points exactly as the brief requires:

  issued.py   -> signed edition run (default publication spec)
  verify.py   -> ordinary bare-piece evidence review / attribution / location

Then it builds the library handover list, signed placement result (size + damp
repair labels), custodian fire-box inventory and runs the new ``fire_cabinet``
workflow.  The script exercises the four facts in the task:

  1. two real pieces of one backup album series are separated into West/East;
  2. a new recut source + a case-only West permission makes both pieces require
     West -> no feasible same-series cabinet plan;
  3. keeping the original pieces but closing East also fails;
  4. readback + resending the same work order replays the old receipt and moves
     nothing;
  5. two non-conflicting applications commit, while two plans demanding the
     same slot race; the loser reconciles, recomputes and takes another slot;
  6. all receipts are recoverable from JSONL.

Writes out/fire_demo/fire_report.json and FIRE_DEMO_TRANSCRIPT.txt.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from platedoc import firevault, layout
from platedoc.iohelp import load_json, save_json, ensure_dir
from platedoc.pngcodec import read_png, write_png
from platedoc.transforms import crop, transform_piece
from framer import choose_mark_rich_rect
import fire_cabinet as fc

OUT = os.path.join(ROOT, "out", "fire_demo")
ISSUANCE = os.path.join(OUT, "issuance")
BASE = os.path.join(OUT, "baseline")
CONFLICT = os.path.join(OUT, "conflict_lining")
EAST_CLOSED = os.path.join(OUT, "east_closed")
ANOM = os.path.join(OUT, "anomalies")
CASES = os.path.join(OUT, "cases")
VAULT_BASE = os.path.join(OUT, "vault_baseline")
CONC_DIR = os.path.join(OUT, "concurrency")

WO_BASE = "WO-FIRE-BASE-001"
CUSTODIAN_SEED_HEX = "2a" * 32
PLACEMENT_SEED = bytes(range(32))
RACE_SEED = bytes([(i * 5 + 1) % 256 for i in range(32)])
FIXED_NOW = datetime(2026, 12, 1, 1, 20, 0, tzinfo=timezone.utc)

transcript = []


def log(line=""):
    print(line)
    transcript.append(line)


def run(cmd, description):
    log("\n$ %s" % " ".join(str(x) for x in cmd))
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if r.stdout:
        log(r.stdout.rstrip())
    if r.returncode != 0:
        if r.stderr:
            log(r.stderr.rstrip())
        raise RuntimeError("command failed (%s): %s" % (description,
                                                        r.returncode))
    return r.stdout


def sha_file(path):
    return firevault.file_sha256(path)


def cut_mark_piece(comp, edition, out_png, rot, factor, qb=8, rect=None,
                   issuance=ISSUANCE):
    manifest = load_json(os.path.join(issuance, "edition_manifest.json"))
    spec = load_json(os.path.join(issuance, "layout_spec.json"))
    plate = read_png(os.path.join(issuance, "plates",
                                  "plate_c%d_e%d.png" % (comp, edition)))
    if rect is None:
        blocks = layout.manifest_tiles(manifest, comp, edition)
        rect = choose_mark_rich_rect(blocks, spec.get("protected_rects", []))
    piece = crop(plate, *rect)
    piece = transform_piece(piece, rotation=rot, factor=factor,
                            quant_bits=qb)
    ensure_dir(os.path.dirname(out_png))
    write_png(out_png, piece)
    return {"rect": list(rect), "received_size": [piece.width, piece.height],
            "sha256": sha_file(out_png)}


def write_sheet(path, pieces):
    sheet = {"format": "platedoc-swap-sheet-v1",
             "note": "fire-cabinet demo bare pieces; provenance outside PNG",
             "pieces": pieces}
    save_json(path, sheet)
    return sheet


def run_verify(sheet_path, out_dir, issuance=ISSUANCE):
    run([sys.executable, os.path.join(ROOT, "verify.py"),
         "--issuance", issuance, "--sheet", sheet_path, "--out", out_dir],
        "ordinary verify entry")
    return load_json(os.path.join(out_dir, "review_report.json"))


def make_inventory(inventory_version=11, east_available=True,
                   east_status="open", extra_slots_w=0, extra_slots_e=0):
    w_slots = [
        {"slot_id": "W-OLD", "capacity_mm": [360, 300], "status": "available",
         "occupied_by": "OLD-YI-W", "occupied_item_id": "OLD-YI-PIECE-W",
         "occupied_work_order_id": "WO-OLD-YI-W",
         "occupied_receipt_id": "RCV-OLD-YI-W",
         "label": "库藏方乙册系·西盒既有备份"},
        {"slot_id": "W-01", "capacity_mm": [360, 300], "status": "available"},
    ]
    e_slots = [
        {"slot_id": "E-OLD", "capacity_mm": [360, 300], "status": "available",
         "occupied_by": "OLD-YI-E", "occupied_item_id": "OLD-YI-PIECE-E",
         "occupied_work_order_id": "WO-OLD-YI-E",
         "occupied_receipt_id": "RCV-OLD-YI-E",
         "label": "库藏方乙册系·东盒既有备份"},
        {"slot_id": "E-01", "capacity_mm": [360, 300], "status": "available"},
    ]
    for i in range(2, 2 + extra_slots_w):
        w_slots.append({"slot_id": "W-%02d" % i, "capacity_mm": [360, 300],
                        "status": "available"})
    for i in range(2, 2 + extra_slots_e):
        e_slots.append({"slot_id": "E-%02d" % i, "capacity_mm": [360, 300],
                        "status": "available"})
    return {
        "format": firevault.SCHEMA_INVENTORY,
        "custodian": "保管人·周慎（已检防火盒）",
        "inventory_version": inventory_version,
        "inspected": True,
        "zone_availability": {
            "ZONE_W": {"name": "西火隔区", "available": True,
                        "inspection": "已检/区域可用清单在册"},
            "ZONE_E": {"name": "东火隔区", "available": east_available,
                        "inspection": "已检" if east_available else "临时关闭"},
        },
        "boxes": [
            {"box_id": "BOX_W", "name": "西防火盒", "zone_id": "ZONE_W",
             "inspected": True, "status": "open",
             "linings": ["LIN-STANDARD", "LIN-DAMP", "LIN-W-DAMP"],
             "slots": w_slots},
            {"box_id": "BOX_E", "name": "东防火盒", "zone_id": "ZONE_E",
             "inspected": True, "status": east_status,
             "linings": ["LIN-STANDARD", "LIN-DAMP", "LIN-E-DAMP"],
             "slots": e_slots},
        ],
    }


def build_placement(path, work_order_id, review, specs):
    review_by_id = {p["piece_id"]: p for p in review["pieces"]}
    findings = []
    for spec in specs:
        pid = spec["piece_id"]
        rp = review_by_id[pid]
        conf = rp["attribution"][0]
        rng = rp["original_range"]
        px_per_mm = 2
        finding = {
            "piece_id": pid,
            "title": spec.get("title", pid),
            "object_sha256": rp["source_sha256"],
            "source": {"issuance": review.get("issuance"),
                       "comp": conf["comp"], "edition": conf["edition"]},
            "original_range": rng,
            "received_size": rp.get("size"),
            "px_per_mm": px_per_mm,
            "dimensions_mm": [round((rng[2] - rng[0]) / px_per_mm, 1),
                              round((rng[3] - rng[1]) / px_per_mm, 1)],
            "repair_labels": spec.get("repair_labels", []),
            "required_lining_id": spec.get("required_lining_id",
                                           "LIN-STANDARD"),
            "lining_basis": spec.get("lining_basis",
                                    "无受潮修补标签，使用普通衬层"),
            "allowed_box_ids": spec.get("allowed_box_ids"),
            "placed_by": "原版印样验证室·落位验版员",
            "placed_at": "2026-12-01T09:10:00+08:00",
        }
        findings.append(finding)
    placement = {
        "format": firevault.SCHEMA_PLACEMENT,
        "work_order_id": work_order_id,
        "issued_at": "2026-12-01T09:12:00+08:00",
        "findings": findings,
    }
    firevault.sign_placement(placement, PLACEMENT_SEED)
    save_json(path, placement)
    return placement


def handover_baseline():
    return {
        "format": firevault.SCHEMA_HANDOVER,
        "handover_id": "HO-FIRE-2026-001",
        "depository": "库藏方·成套交接单",
        "issued_at": "2026-12-01T08:30:00+08:00",
        "note": "两片真实样件来自同一构图 c0 的两个签版/实裁版次，互为备份册系",
        "protected_items": [
            {"protected_item_id": "PI-HUA-C0-E0",
             "title": "《教学纹样》c0 册系 e0 签版正本（样件甲）",
             "piece_ids": ["sample_a"], "series_id": "SER-HUA-C0-BACKUP",
             "backup_role": "primary", "indivisible": True,
             "declared_source": {"issuance": "out/fire_demo/issuance",
                                 "comp": 0, "edition": 0},
             "separation": "same_series_different_fire_zones"},
            {"protected_item_id": "PI-HUA-C0-E1",
             "title": "《教学纹样》c0 册系 e1 实裁互备本（样件乙）",
             "piece_ids": ["sample_b"], "series_id": "SER-HUA-C0-BACKUP",
             "backup_role": "backup", "indivisible": True,
             "declared_source": {"issuance": "out/fire_demo/issuance",
                                 "comp": 0, "edition": 1},
             "separation": "same_series_different_fire_zones"},
        ],
        "series": {
            "SER-HUA-C0-BACKUP": {
                "name": "同构图 c0 互为备份册系（e0/e1）",
                "rule": "同册系备份必须分入不同火隔区",
            }
        },
    }


def write_case(path, wo, sheet_rel, review_rel, handover_rel, placement_rel,
               inventory_rel, constraints=None, issuance_rel="../issuance"):
    case = {
        "work_order_id": wo,
        "operator": "保管人·周慎",
        "evaluated_at": "2026-12-01T09:15:00+08:00",
        "sheet": sheet_rel,
        "review_report": review_rel,
        "handover": handover_rel,
        "placement": placement_rel,
        "inventory": inventory_rel,
        "issuance": issuance_rel,
        "item_constraints": constraints or {},
    }
    save_json(path, case)
    return path


def gate_from_case(path):
    case = fc.load_case(str(path))
    return fc.build_gate(case)


def co_location(inventory, receipt):
    norm = firevault.normalize_inventory(inventory)
    out = []
    for a in receipt["assignments"]:
        mates = []
        for sid, slot in norm["slots"].items():
            if slot["box_id"] != a["box_id"] or sid == a["slot_id"]:
                continue
            if slot.get("occupied_by"):
                mates.append({"slot_id": sid, "occupant": slot["occupied_by"],
                              "label": slot.get("label"),
                              "item_id": slot.get("occupied_item_id")})
        out.append({"piece_id": a["piece_id"], "assigned_slot": a["slot_id"],
                    "box_id": a["box_id"], "zone_id": a["zone_id"],
                    "same_box_existing_backups": mates})
    return out


def make_synthetic_gate(wo, pieces):
    return {
        "format": firevault.SCHEMA_GATE,
        "work_order_id": wo,
        "status": "ready",
        "accepted": pieces,
        "held": [],
        "request_sha256": firevault.hash_obj({"work_order_id": wo,
                                              "pieces": pieces}),
    }


def main():
    if os.path.exists(OUT):
        shutil.rmtree(OUT)
    ensure_dir(OUT)
    ensure_dir(CASES)
    report = {"scenario": "fire_cabinet_demo", "date": "2026-12-01",
              "checks": {}}

    log("=" * 72)
    log("消防隔柜端到端演示 / fire-separated cabinet workflow")
    log("=" * 72)

    # 1) Ordinary signed issuance ------------------------------------------------
    log("\n[1] 原入口：发行签版样 run")
    run([sys.executable, os.path.join(ROOT, "issued.py"),
         "--out", ISSUANCE, "--comps", "0", "--editions", "0,1"],
        "issue signed run")

    # 2) Two genuine same-series pieces, cut/transformed with ordinary tools ----
    log("\n[2] 用普通裁片工具制作两片真实样件（旋转/放大仍可验源）")
    ensure_dir(BASE)
    meta_a = cut_mark_piece(0, 0, os.path.join(BASE, "sample_a.png"),
                            rot=1, factor=2)
    meta_b = cut_mark_piece(0, 1, os.path.join(BASE, "sample_b.png"),
                            rot=2, factor=1)
    sheet_base = write_sheet(os.path.join(BASE, "sheet.json"), [
        {"id": "sample_a", "png": "sample_a.png"},
        {"id": "sample_b", "png": "sample_b.png"},
    ])
    log("sample_a c0-e0 -> %s" % meta_a)
    log("sample_b c0-e1 -> %s" % meta_b)

    log("\n[3] 普通验版入口复核两片")
    review_base = run_verify(os.path.join(BASE, "sheet.json"),
                              os.path.join(BASE, "review"))
    base_verdicts = {p["piece_id"]: {"verdict": p["verdict"],
                                    "edition": p["attribution"][0]["edition"]
                                    if p["attribution"] else None,
                                    "range": p.get("original_range")}
                    for p in review_base["pieces"]}
    log("baseline review: %s" % base_verdicts)
    assert all(v["verdict"] == "attributed" for v in base_verdicts.values()), \
        "baseline pieces must be attributed by ordinary verify"

    # 3) New recut of second piece for the lining-conflict scenario --------------
    log("\n[4] 新版重裁第二件（本次签过的实物为准）")
    ensure_dir(CONFLICT)
    shutil.copyfile(os.path.join(BASE, "sample_a.png"),
                    os.path.join(CONFLICT, "sample_a.png"))
    meta_new_b = cut_mark_piece(0, 1,
                                os.path.join(CONFLICT, "sample_b_recut.png"),
                                rot=1, factor=2)
    sheet_conflict = write_sheet(os.path.join(CONFLICT, "sheet.json"), [
        {"id": "sample_a", "png": "sample_a.png"},
        {"id": "sample_b_recut", "png": "sample_b_recut.png"},
    ])
    review_conflict = run_verify(os.path.join(CONFLICT, "sheet.json"),
                                 os.path.join(CONFLICT, "review"))
    conflict_verdicts = {p["piece_id"]: p["verdict"]
                         for p in review_conflict["pieces"]}
    log("recut review: %s (%s)" % (conflict_verdicts, meta_new_b))
    assert conflict_verdicts["sample_b_recut"] == "attributed"

    # 4) An undecidable protected piece for the bench-hold demonstration --------
    log("\n[5] 缺源/不可定源样例：保护色片走普通验版仍不可定版")
    ensure_dir(ANOM)
    spec = load_json(os.path.join(ISSUANCE, "layout_spec.json"))
    px0, py0, px1, py1 = spec["protected_rects"][0]
    plate = read_png(os.path.join(ISSUANCE, "plates", "plate_c0_e1.png"))
    unclear = crop(plate, max(0, px0 - 24), max(0, py0 - 24),
                   min(1248, px1 + 24), min(992, py1 + 24))
    unclear_path = os.path.join(ANOM, "unclear_protected.png")
    write_png(unclear_path, unclear)
    sheet_unclear = write_sheet(os.path.join(ANOM, "sheet_unclear.json"), [
        {"id": "unclear_piece", "png": "unclear_protected.png"}])
    review_unclear = run_verify(os.path.join(ANOM, "sheet_unclear.json"),
                                os.path.join(ANOM, "review_unclear"))
    assert review_unclear["pieces"][0]["verdict"] == "undecidable"

    # 5) Fixture documents: handover, placement, inventories, cases --------------
    log("\n[6] 落位结果、成套交接单与保管人库房清单")
    handover_base = handover_baseline()
    handover_path = os.path.join(OUT, "handover_baseline.json")
    save_json(handover_path, handover_base)

    placement_base = build_placement(os.path.join(OUT, "placement_baseline.json"),
                                     WO_BASE, review_base, [
        {"piece_id": "sample_a", "title": "样件甲·c0-e0 签版正本",
         "repair_labels": [], "required_lining_id": "LIN-STANDARD",
         "lining_basis": "无受潮修补标签"},
        {"piece_id": "sample_b", "title": "样件乙·c0-e1 实裁互备本",
         "repair_labels": ["damp_repair"], "required_lining_id": "LIN-DAMP",
         "lining_basis": "落位结果记录受潮修补标签，配普通通用防潮衬层 LIN-DAMP；东西盒均有"},
    ])
    assert firevault.verify_placement(placement_base)

    inventory_base = make_inventory(inventory_version=11)
    inventory_base_path = os.path.join(OUT, "inventory_baseline.json")
    save_json(inventory_base_path, inventory_base)

    case_base_path = write_case(
        os.path.join(CASES, "baseline_case.json"), WO_BASE,
        "../baseline/sheet.json",
        "../baseline/review/review_report.json",
        "../handover_baseline.json",
        "../placement_baseline.json",
        "../inventory_baseline.json")

    # Conflict documents: A is case-permitted to West only; recut B needs the
    # West-specific matched damp lining.
    handover_conflict = copy.deepcopy(handover_base)
    handover_conflict["handover_id"] = "HO-FIRE-2026-CONFLICT-LINING"
    handover_conflict["protected_items"][1]["piece_ids"] = ["sample_b_recut"]
    handover_conflict["protected_items"][1]["protected_item_id"] = "PI-HUA-C0-E1-RECUT"
    save_json(os.path.join(OUT, "handover_conflict_lining.json"),
              handover_conflict)
    placement_conflict = build_placement(
        os.path.join(OUT, "placement_conflict_lining.json"),
        "WO-FIRE-CONFLICT-LINING", review_conflict, [
        {"piece_id": "sample_a", "title": "样件甲（本案许可件）",
         "repair_labels": [], "required_lining_id": "LIN-STANDARD",
         "allowed_box_ids": ["BOX_W"],
         "lining_basis": "本案现场确权许可：第一件因该案只能使用西盒"},
        {"piece_id": "sample_b_recut", "title": "样件乙·新版重裁件",
         "repair_labels": ["damp_repair"],
         "required_lining_id": "LIN-W-DAMP",
         "lining_basis": "新版重裁验源的受潮修补标签只能配西盒配套衬层 LIN-W-DAMP；东盒仅有 LIN-E-DAMP"},
    ])
    inventory_conflict = make_inventory(inventory_version=12)
    save_json(os.path.join(OUT, "inventory_conflict_lining.json"),
              inventory_conflict)
    case_conflict_path = write_case(
        os.path.join(CASES, "conflict_lining_case.json"),
        "WO-FIRE-CONFLICT-LINING",
        "../conflict_lining/sheet.json",
        "../conflict_lining/review/review_report.json",
        "../handover_conflict_lining.json",
        "../placement_conflict_lining.json",
        "../inventory_conflict_lining.json")

    # East-closed variant uses the ORIGINAL verified pieces.
    inventory_east_closed = make_inventory(
        inventory_version=13, east_available=False, east_status="closed")
    inventory_east_path = os.path.join(OUT, "inventory_east_closed.json")
    save_json(inventory_east_path, inventory_east_closed)
    case_east_path = write_case(
        os.path.join(CASES, "east_closed_case.json"),
        "WO-FIRE-EAST-CLOSED",
        "../baseline/sheet.json",
        "../baseline/review/review_report.json",
        "../handover_baseline.json",
        "../placement_baseline.json",
        "../inventory_east_closed.json")

    # 6) Happy path through the actual CLI eager-reservation transaction --------
    log("\n[7] 基线可签：CLI 预占->逐项确权->签收（eager path）")
    receipt_out = os.path.join(VAULT_BASE, "baseline_receipt.json")
    submit_cmd = [sys.executable, os.path.join(ROOT, "fire_cabinet.py"),
                  "submit", "--case", case_base_path,
                  "--store-dir", VAULT_BASE, "--strategy",
                  firevault.STRATEGY_EAGER,
                  "--sign-seed-hex", CUSTODIAN_SEED_HEX,
                  "--receipt-out", receipt_out]
    submit_out = run(submit_cmd, "baseline eager submit")
    baseline_receipt = load_json(receipt_out)
    assert baseline_receipt["status"] == "confirmed"
    assert firevault.verify_receipt(baseline_receipt)
    assigned = {(a["piece_id"]): (a["slot_id"], a["box_id"], a["zone_id"])
                for a in baseline_receipt["assignments"]}
    log("baseline assignment: %s" % assigned)
    assert assigned["sample_a"] == ("W-01", "BOX_W", "ZONE_W")
    assert assigned["sample_b"] == ("E-01", "BOX_E", "ZONE_E")
    assert assigned["sample_a"][2] != assigned["sample_b"][2]

    co = co_location(inventory_base, baseline_receipt)
    report["baseline"] = {
        "receipt_id": baseline_receipt["receipt_id"],
        "strategy": baseline_receipt["strategy"],
        "assignments": baseline_receipt["assignments"],
        "co_location_with_existing_backups": co,
        "answer": "样件甲与乙册系西备份 OLD-YI-W 同关在西防火盒 BOX_W（W-01 对 W-OLD）；"
                  "样件乙与乙册系东备份 OLD-YI-E 同关在东防火盒 BOX_E（E-01 对 E-OLD）。"
                  "两片同属 SER-HUA-C0-BACKUP，按规则分处西/东不同火隔区，不互为同格。",
    }
    log("结论：%s" % report["baseline"]["answer"])

    # 7) Readback + identical resend: replay old receipt only ------------------
    log("\n[8] 库管回读签收确认，再重发同一工单（只验旧单，不移件）")
    readback_out = run([sys.executable, os.path.join(ROOT, "fire_cabinet.py"),
                        "readback", "--store-dir", VAULT_BASE,
                        "--work-order", WO_BASE],
                       "custodian readback")
    assert "hash/signature_valid=True" in readback_out
    resend_out = run(submit_cmd, "resend identical work order")
    result_line = [line for line in resend_out.splitlines()
                   if line.startswith("RESULT_JSON ")][-1]
    replay_result = json.loads(result_line[len("RESULT_JSON "):])
    log("resend result: %s" % replay_result)
    assert replay_result["replayed_existing_receipt"] is True
    receipts_after = firevault.read_jsonl(
        os.path.join(VAULT_BASE, "signing_receipts.jsonl"))
    wo_receipts = [r for r in receipts_after if r["work_order_id"] == WO_BASE]
    assert len(wo_receipts) == 1, "duplicate resend must not create receipt"
    recover_path = os.path.join(OUT, "recovered_baseline.json")
    run([sys.executable, os.path.join(ROOT, "fire_cabinet.py"),
         "recover", "--store-dir", VAULT_BASE,
         "--inventory", inventory_base_path, "--out", recover_path],
        "recover baseline from receipts")
    recovered = load_json(recover_path)
    assert recovered["receipts_read"] == 1
    assert all(recovered["receipt_signatures_valid"])
    assert recovered["rebuilt_occupancy"]["W-01"]["work_order_id"] == WO_BASE
    assert recovered["rebuilt_occupancy"]["E-01"]["work_order_id"] == WO_BASE
    report["reissue_same_work_order"] = {
        "readback_signature_valid": True,
        "resend_replayed": True,
        "receipt_count_for_work_order": len(wo_receipts),
        "recovered_slots": {sid: c["work_order_id"]
                            for sid, c in recovered["rebuilt_occupancy"].items()
                            if c.get("source") == "confirmed_receipt"},
    }

    # 8) Lining/permission conflict must have no plan and no receipt -----------
    log("\n[9] 冲突一：新版第二件只能用西盒配套衬层，第一件本案也只许西盒")
    gate_conflict = gate_from_case(case_conflict_path)
    assert gate_conflict["status"] == "ready", gate_conflict["held"]
    conflict_result = {"gate": gate_conflict}
    try:
        firevault.plan_for_gate(gate_conflict, inventory_conflict,
                                strategy=firevault.STRATEGY_ISOLATED)
        raise AssertionError("lining conflict must be infeasible")
    except firevault.NoFeasiblePlan as exc:
        conflict_result["status"] = "no_feasible_plan"
        conflict_result["diagnostics"] = exc.diagnostics
        codes = exc.diagnostics["reason_codes"]
        log("diagnostics codes: %s" % codes)
        for sc in exc.diagnostics["series_conflicts"]:
            log("series conflict: %s" % json.dumps(sc, ensure_ascii=False))
        assert "same_series_zone_separation_impossible" in codes
        zones = exc.diagnostics["series_conflicts"][0]["allowed_zones"]
        assert zones["sample_a"] == ["ZONE_W"]
        assert zones["sample_b_recut"] == ["ZONE_W"]
    save_json(os.path.join(CONFLICT, "conflict_result.json"), conflict_result)
    report["lining_conflict"] = conflict_result
    report["checks"]["lining_conflict_rejected"] = True

    # 9) Original pieces + East closed also impossible -------------------------
    log("\n[10] 冲突二：仍用原验件，只关闭东盒")
    ensure_dir(EAST_CLOSED)
    gate_east = gate_from_case(case_east_path)
    assert gate_east["status"] == "ready"
    east_result = {"gate": gate_east}
    try:
        firevault.plan_for_gate(gate_east, inventory_east_closed)
        raise AssertionError("closed East must make same-series batch infeasible")
    except firevault.NoFeasiblePlan as exc:
        east_result["status"] = "no_feasible_plan"
        east_result["diagnostics"] = exc.diagnostics
        log("east-closed codes: %s" % exc.diagnostics["reason_codes"])
        assert "same_series_zone_separation_impossible" in \
            exc.diagnostics["reason_codes"]
    save_json(os.path.join(EAST_CLOSED, "east_closed_result.json"), east_result)
    report["east_closed"] = east_result
    report["checks"]["east_closed_rejected"] = True

    # 10) Verification-bench hold categories -----------------------------------
    log("\n[11] 核验台三类截留：缺片 / 来源不明 / 备份声明冲突")
    handover_anom = {
        "format": firevault.SCHEMA_HANDOVER,
        "handover_id": "HO-ANOM-UNCLEAR",
        "protected_items": [{"protected_item_id": "PI-UNCLEAR",
                            "piece_ids": ["unclear_piece"],
                            "series_id": "SER-UNCLEAR",
                            "declared_source": {"comp": 0, "edition": 1}}],
        "series": {"SER-UNCLEAR": {"name": "待定册系"}},
    }
    gate_unclear = firevault.evaluate_work_order(
        {"work_order_id": "WO-ANOM-UNCLEAR"}, review_unclear, handover_anom,
        sheet=sheet_unclear, sheet_dir=ANOM)
    assert any(h["reason_code"] == firevault.SOURCE_UNRESOLVED
               for h in gate_unclear["held"])

    missing_sheet = {"pieces": [{"id": "missing_piece", "png": "missing.png"}]}
    missing_review = {"summary": {"manifest_signature_valid": True},
                      "pieces": []}
    missing_handover = {
        "protected_items": [{"protected_item_id": "PI-MISSING",
                             "piece_ids": ["missing_piece"],
                             "series_id": "SER-MISSING",
                             "declared_source": {"comp": 0, "edition": 0}}]}
    gate_missing = firevault.evaluate_work_order(
        {"work_order_id": "WO-ANOM-MISSING"}, missing_review, missing_handover,
        sheet=missing_sheet, sheet_dir=ANOM)
    assert any(h["reason_code"] == firevault.MISSING_PIECE
               for h in gate_missing["held"])

    handover_bad = copy.deepcopy(handover_base)
    handover_bad["protected_items"][0]["declared_source"]["comp"] = 1
    gate_decl_conflict = firevault.evaluate_work_order(
        {"work_order_id": "WO-ANOM-DECL"}, review_base, handover_bad,
        placement=placement_base,
        sheet=sheet_base, sheet_dir=BASE)
    assert any(h["reason_code"] == firevault.DECLARATION_CONFLICT
               for h in gate_decl_conflict["held"])
    anomaly_report = {
        "unclear_source": gate_unclear["held"],
        "missing_piece": gate_missing["held"],
        "declaration_conflict": gate_decl_conflict["held"],
    }
    save_json(os.path.join(ANOM, "gate_anomalies.json"), anomaly_report)
    report["verification_bench_holds"] = anomaly_report
    report["checks"]["three_hold_categories"] = True

    # 11) Concurrency: two non-conflicting apps + same slot race + recompute ----
    log("\n[12] 并发/事务演示：两个不冲突申请、同一格同时被需要、败者重算")
    ensure_dir(CONC_DIR)
    inv_conc = make_inventory(inventory_version=21, extra_slots_w=4,
                               extra_slots_e=4)
    save_json(os.path.join(CONC_DIR, "inventory_concurrency.json"), inv_conc)
    ledger = firevault.VaultLedger(inv_conc, operator="库房签收台",
                                    now=lambda: FIXED_NOW)
    conc = {}

    gate_nc1 = make_synthetic_gate("APP-NC-1", [
        {"piece_id": "nc1_a", "protected_item_id": "PI-NC1-A",
         "series_id": "SER-NC-1", "dimensions_mm": [120, 100],
         "required_lining_ids": ["LIN-STANDARD"]},
        {"piece_id": "nc1_b", "protected_item_id": "PI-NC1-B",
         "series_id": "SER-NC-1", "dimensions_mm": [120, 100],
         "required_lining_ids": ["LIN-STANDARD"]},
    ])
    plan_nc1 = ledger.plan(gate_nc1)
    r1, replay1 = ledger.commit_isolated(plan_nc1, gate_nc1,
                                         signer=(RACE_SEED, None))
    conc["nonconflicting_app_1"] = {
        "receipt_id": r1["receipt_id"], "replayed": replay1,
        "assignments": [{"piece_id": a["piece_id"], "slot": a["slot_id"],
                         "zone": a["zone_id"]} for a in r1["assignments"]]}
    log("APP-NC-1 -> %s" % conc["nonconflicting_app_1"]["assignments"])
    assert [a["slot_id"] for a in r1["assignments"]] == ["W-01", "E-01"]

    gate_nc2 = make_synthetic_gate("APP-NC-2", [
        {"piece_id": "nc2_a", "protected_item_id": "PI-NC2-A",
         "series_id": "SER-NC-2", "dimensions_mm": [110, 90],
         "required_lining_ids": ["LIN-STANDARD"]},
        {"piece_id": "nc2_b", "protected_item_id": "PI-NC2-B",
         "series_id": "SER-NC-2", "dimensions_mm": [110, 90],
         "required_lining_ids": ["LIN-STANDARD"]},
    ])
    plan_nc2 = ledger.plan(gate_nc2)
    r2, replay2 = ledger.commit_isolated(plan_nc2, gate_nc2,
                                         signer=(RACE_SEED, None))
    conc["nonconflicting_app_2"] = {
        "receipt_id": r2["receipt_id"], "replayed": replay2,
        "assignments": [{"piece_id": a["piece_id"], "slot": a["slot_id"],
                         "zone": a["zone_id"]} for a in r2["assignments"]]}
    log("APP-NC-2 -> %s" % conc["nonconflicting_app_2"]["assignments"])
    assert [a["slot_id"] for a in r2["assignments"]] == ["W-02", "E-02"]

    gate_c = make_synthetic_gate("RACE-C", [{
        "piece_id": "race_c", "protected_item_id": "PI-RACE-C",
        "series_id": "SER-RACE-C", "dimensions_mm": [100, 80],
        "required_lining_ids": ["LIN-STANDARD"], "allowed_box_ids": ["BOX_W"]}])
    gate_d = make_synthetic_gate("RACE-D", [{
        "piece_id": "race_d", "protected_item_id": "PI-RACE-D",
        "series_id": "SER-RACE-D", "dimensions_mm": [100, 80],
        "required_lining_ids": ["LIN-STANDARD"], "allowed_box_ids": ["BOX_W"]}])
    plan_c = ledger.plan(gate_c)
    plan_d = ledger.plan(gate_d)
    assert plan_c["assignments"][0]["slot_id"] == "W-03"
    assert plan_d["assignments"][0]["slot_id"] == "W-03"
    conc["same_slot_demand"] = {"slot": "W-03",
                                "plan_c": plan_c["plan_id"],
                                "plan_d": plan_d["plan_id"]}
    log("RACE-C and RACE-D both plan W-03; starting barrier race")

    barrier = threading.Barrier(2)
    race_results = {}

    def race_worker(name, gate, plan):
        barrier.wait()
        try:
            receipt, replayed = ledger.commit_isolated(
                plan, gate, signer=(RACE_SEED, None))
            race_results[name] = {"won": True, "receipt_id": receipt["receipt_id"],
                                  "slot": receipt["assignments"][0]["slot_id"],
                                  "replayed": replayed}
        except firevault.ReconcileConflict as exc:
            race_results[name] = {"won": False,
                                  "error": type(exc).__name__,
                                  "conflicts": exc.conflicts}
        except Exception as exc:  # pragma: no cover - defensive demo reporting
            race_results[name] = {"won": False, "error": type(exc).__name__,
                                  "detail": str(exc)}

    t_c = threading.Thread(target=race_worker, args=("C", gate_c, plan_c))
    t_d = threading.Thread(target=race_worker, args=("D", gate_d, plan_d))
    t_c.start(); t_d.start(); t_c.join(); t_d.join()
    conc["race_outcome"] = race_results
    log("race outcome: %s" % json.dumps(race_results, ensure_ascii=False))
    winners = [n for n, r in race_results.items() if r.get("won")]
    losers = [n for n, r in race_results.items() if not r.get("won")]
    assert len(winners) == 1 and len(losers) == 1
    loser_name = losers[0]
    loser_gate = gate_c if loser_name == "C" else gate_d
    retry_plan = ledger.plan(loser_gate)
    retry_receipt, _ = ledger.commit_isolated(retry_plan, loser_gate,
                                             signer=(RACE_SEED, None))
    conc["loser_recompute"] = {
        "loser": loser_name,
        "original_slot": "W-03",
        "retry_plan": retry_plan["plan_id"],
        "new_slot": retry_receipt["assignments"][0]["slot_id"],
        "receipt_id": retry_receipt["receipt_id"],
    }
    log("loser %s recomputed -> %s"
        % (loser_name, conc["loser_recompute"]["new_slot"]))
    assert conc["loser_recompute"]["new_slot"] == "W-04"

    # Eager path in the same shared ledger, after the optimistic race.
    gate_eager = make_synthetic_gate("APP-EAGER-3", [
        {"piece_id": "eager_a", "protected_item_id": "PI-EAGER-A",
         "series_id": "SER-EAGER", "dimensions_mm": [120, 100],
         "required_lining_ids": ["LIN-STANDARD"]},
        {"piece_id": "eager_b", "protected_item_id": "PI-EAGER-B",
         "series_id": "SER-EAGER", "dimensions_mm": [120, 100],
         "required_lining_ids": ["LIN-DAMP"]},
    ])
    eager_receipt, eager_plan = ledger.submit_eager(
        gate_eager, signer=(RACE_SEED, None), ttl_seconds=600)
    conc["eager_application"] = {
        "receipt_id": eager_receipt["receipt_id"],
        "plan_id": eager_plan["plan_id"],
        "assignments": [{"piece_id": a["piece_id"], "slot": a["slot_id"],
                         "box": a["box_id"], "zone": a["zone_id"],
                         "lining": a["lining_id"]}
                        for a in eager_receipt["assignments"]]}
    log("eager APP-EAGER-3 -> %s" % conc["eager_application"]["assignments"])
    assert [a["slot_id"] for a in eager_receipt["assignments"]] == ["W-05", "E-03"]
    assert eager_receipt["assignments"][1]["lining_id"] == "LIN-DAMP"

    # Persist every confirmed receipt and recover a fresh ledger from JSONL.
    receipts_path = os.path.join(CONC_DIR, "signing_receipts.jsonl")
    for r in ledger.receipts:
        firevault.append_jsonl(receipts_path, r)
    save_json(os.path.join(CONC_DIR, "vault_state.json"),
              ledger.state_snapshot())
    recovered_conc = firevault.VaultLedger(inv_conc, receipts=ledger.receipts)
    assert set(recovered_conc.occupancy) == set(ledger.occupancy)
    for sid, claim in ledger.occupancy.items():
        assert recovered_conc.occupancy[sid]["receipt_id"] == claim["receipt_id"]
    conc["recovery_from_receipts"] = {
        "receipts": len(ledger.receipts),
        "occupied_slots": sorted(ledger.occupancy),
        "recovered_match": True,
        "all_receipt_signatures_valid": [firevault.verify_receipt(r)
                                         for r in ledger.receipts],
    }
    report["concurrency"] = conc
    report["checks"]["two_nonconflicting_apps"] = True
    report["checks"]["same_slot_race_one_winner_recompute"] = True
    report["checks"]["both_transaction_paths_recoverable"] = True

    # 12) Final report ----------------------------------------------------------
    report["checks"]["all_demo_assertions_passed"] = True
    report["baseline_review"] = base_verdicts
    report["conflict_review"] = conflict_verdicts
    save_json(os.path.join(OUT, "fire_report.json"), report)
    with open(os.path.join(OUT, "FIRE_DEMO_TRANSCRIPT.txt"), "w",
              encoding="utf-8") as f:
        f.write("\n".join(transcript) + "\n")

    log("\n" + "=" * 72)
    log("ALL FIRE-CABINET DEMO CHECKS PASSED")
    log("report: %s" % os.path.join(OUT, "fire_report.json"))
    log("transcript: %s" % os.path.join(OUT, "FIRE_DEMO_TRANSCRIPT.txt"))
    log("=" * 72)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log("\nDEMO FAILED: %r" % exc)
        ensure_dir(OUT)
        with open(os.path.join(OUT, "FIRE_DEMO_TRANSCRIPT.txt"), "w",
                  encoding="utf-8") as f:
            f.write("\n".join(transcript) + "\n")
        raise
