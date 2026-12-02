"""firevault.py -- 消防隔柜分柜、核验确权与签收事务引擎。

This module is the "消防隔柜" layer requested on top of PlateDoc's ordinary
evidence review.  It deliberately does not decode images itself: the normal
``verify.py`` entry point still produces the signed-edition / actual-cut
attribution, and this layer consumes that report together with

  * the depository's complete-set handover list (成套交接单),
  * the placed verification result (落位验版结果: size + repair labels),
  * the custodian's inspected fire-box inventory (boxes, slots, linings, zones).

The allocation rules are small and explicit:

  * every accepted piece occupies exactly one slot;
  * pieces in the same mutually-backing album series must use different
    fire-separated zones;
  * a piece carrying a damp/repair label must go to a box equipped with the
    matching lining;
  * box/zone inspection, availability, permissions and physical fit are all
    checked;
  * a whole work order is committable only when its gate is ``ready``.

Two transaction styles are supported and both can be reconstructed from
confirmed signing receipts (``signing_receipts.jsonl``):

  * ``eager_reservation``: reserve candidate slots near signing, finish the
    item-by-item rights check, then convert the reservation to a receipt;
  * ``isolated_snapshot``: compute a plan from a warehouse snapshot without
    holding slots, then reconcile the chosen slots once at commit and recompute
    if the warehouse positions changed.

Unsuccessful attempts raise before a receipt is appended and therefore do not
change occupancy for the next case.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import ed25519
from .common import canonical_bytes, sha256_hex

SCHEMA_GATE = "fire-vault-gate-v1"
SCHEMA_PLAN = "fire-vault-plan-v1"
SCHEMA_RECEIPT = "fire-vault-signing-receipt-v1"
SCHEMA_STATE = "fire-vault-state-v1"
SCHEMA_PLACEMENT = "platedoc-placement-v1"
SCHEMA_HANDOVER = "library-set-handover-v1"
SCHEMA_INVENTORY = "fire-cabinet-inventory-v1"

# Hold reasons used by the verification bench.  The brief names the first
# three explicitly; the others are integrity/transaction guards.
MISSING_PIECE = "missing_piece"
SOURCE_UNRESOLVED = "source_unresolved"
DECLARATION_CONFLICT = "backup_declaration_conflict"
MANIFEST_INVALID = "manifest_signature_invalid"
VERIFICATION_STALE = "verification_object_changed"
PLACEMENT_MISSING = "placement_result_missing"
PLACEMENT_OBJECT_MISMATCH = "placement_object_mismatch"
PLACEMENT_SIGNATURE_INVALID = "placement_signature_invalid"
HANDOVER_MISSING = "handover_declaration_missing"
DUPLICATE_HANDOVER_PIECE = "duplicate_handover_piece"

STRATEGY_EAGER = "eager_reservation"
STRATEGY_ISOLATED = "isolated_snapshot"


class FireVaultError(RuntimeError):
    """Base class for cabinet workflow errors."""


class GateNotReady(FireVaultError):
    def __init__(self, gate):
        self.gate = gate
        reasons = [h.get("reason_code", "?") for h in gate.get("held", [])]
        super().__init__("work order is held at the verification bench: %s"
                         % ", ".join(reasons))


class NoFeasiblePlan(FireVaultError):
    def __init__(self, message, diagnostics):
        self.diagnostics = diagnostics
        super().__init__(message)


class SlotConflict(FireVaultError):
    def __init__(self, slot_id, detail):
        self.slot_id = slot_id
        self.detail = detail
        super().__init__("slot %s is no longer free: %s" % (slot_id, detail))


class ReconcileConflict(FireVaultError):
    def __init__(self, conflicts):
        self.conflicts = conflicts
        super().__init__("plan reconciliation failed: %s"
                         % json.dumps(conflicts, ensure_ascii=False))


class ReservationError(FireVaultError):
    pass


class DuplicateWorkOrder(FireVaultError):
    pass


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def hash_obj(obj):
    """Stable SHA-256 over the canonical JSON representation."""
    return sha256_hex(canonical_bytes(obj))


def new_id(prefix):
    return "%s-%s" % (prefix, uuid.uuid4().hex[:12])


def now_iso(value=None):
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat(timespec="seconds")
    return str(value)


def parse_iso(value):
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json_atomic(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with open(p, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def append_jsonl(path, obj):
    """Append one compact JSON object per line (true JSONL)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":")) + "\n")


# ---------------------------------------------------------------------------
# placement signature helpers
# ---------------------------------------------------------------------------

def sign_placement(placement, seed):
    """Sign a placement report in place with the pure-Python Ed25519 module."""
    seed, pub = ed25519.keygen(seed)
    placement["public_key"] = pub.hex()
    body = canonical_bytes({k: v for k, v in placement.items()
                            if k != "signature_hex"})
    placement["signature_hex"] = ed25519.sign(seed, pub, body).hex()
    return placement, seed, pub


def verify_placement(placement):
    if not placement:
        return None
    sig_hex = placement.get("signature_hex")
    pub_hex = placement.get("public_key")
    if not sig_hex or not pub_hex:
        return False
    try:
        body = canonical_bytes({k: v for k, v in placement.items()
                                if k != "signature_hex"})
        return ed25519.verify(bytes.fromhex(pub_hex), body,
                               bytes.fromhex(sig_hex))
    except Exception:
        return False


def sign_receipt(receipt, seed):
    seed, pub = ed25519.keygen(seed)
    receipt["signer_public_key"] = pub.hex()
    body = canonical_bytes({k: v for k, v in receipt.items()
                            if k not in ("receipt_sha256", "signature_hex",
                                         "signer_public_key")})
    receipt["signature_hex"] = ed25519.sign(seed, pub, body).hex()
    return receipt


def verify_receipt(receipt):
    sig_hex = receipt.get("signature_hex")
    pub_hex = receipt.get("signer_public_key")
    expected_hash = receipt.get("receipt_sha256")
    body_for_hash = {k: v for k, v in receipt.items()
                     if k not in ("receipt_sha256", "signature_hex",
                                  "signer_public_key")}
    if expected_hash and hash_obj(body_for_hash) != expected_hash:
        return False
    if sig_hex and pub_hex:
        try:
            body = canonical_bytes(body_for_hash)
            if not ed25519.verify(bytes.fromhex(pub_hex), body,
                                   bytes.fromhex(sig_hex)):
                return False
        except Exception:
            return False
    return True


# ---------------------------------------------------------------------------
# Inventory normalization and candidate generation
# ---------------------------------------------------------------------------

def normalize_inventory(inventory):
    """Return indexed copies of zones/boxes/slots and a config fingerprint."""
    inv = copy.deepcopy(inventory or {})
    zones = {}
    for z in inv.get("zones", []):
        zid = z["zone_id"]
        zones[zid] = {
            "zone_id": zid,
            "name": z.get("name", zid),
            "available": bool(z.get("available", True)),
            "inspected": z.get("inspected", True),
            "raw": z,
        }
    for zid, z in inv.get("zone_availability", {}).items():
        if isinstance(z, bool):
            zones.setdefault(zid, {"zone_id": zid, "name": zid,
                                   "available": z, "inspected": True,
                                   "raw": {}})["available"] = z
        else:
            cur = zones.setdefault(zid, {"zone_id": zid, "name": zid,
                                          "available": True, "inspected": True,
                                          "raw": {}})
            cur["name"] = z.get("name", cur["name"])
            cur["available"] = bool(z.get("available", cur["available"]))
            cur["inspected"] = z.get("inspected", cur["inspected"])
            cur["raw"] = z

    boxes = {}
    slots = {}
    for b in inv.get("boxes", []):
        bid = b["box_id"]
        box = {
            "box_id": bid,
            "name": b.get("name", bid),
            "zone_id": b["zone_id"],
            "inspected": bool(b.get("inspected", True)),
            "status": b.get("status", "open"),
            "linings": list(b.get("linings", [])),
            "raw": b,
        }
        boxes[bid] = box
        for s in b.get("slots", []):
            sid = s["slot_id"]
            cap = s.get("capacity_mm") or s.get("dimensions_mm") or [400, 300]
            slot = {
                "slot_id": sid,
                "box_id": bid,
                "zone_id": b["zone_id"],
                "capacity_mm": [int(cap[0]), int(cap[1])],
                "status": s.get("status", "available"),
                "occupied_by": s.get("occupied_by"),
                "occupied_item_id": s.get("occupied_item_id"),
                "occupied_work_order_id": s.get("occupied_work_order_id"),
                "occupied_receipt_id": s.get("occupied_receipt_id"),
                "label": s.get("label"),
                "raw": s,
            }
            slots[sid] = slot

    fingerprint = hash_obj({
        "inventory_version": inv.get("inventory_version"),
        "zones": {zid: {k: v for k, v in z.items() if k != "raw"}
                  for zid, z in sorted(zones.items())},
        "boxes": {bid: {k: v for k, v in b.items() if k != "raw"}
                  for bid, b in sorted(boxes.items())},
        "slots": {sid: {k: v for k, v in s.items() if k != "raw"}
                  for sid, s in sorted(slots.items())},
    })
    return {"inventory": inv, "zones": zones, "boxes": boxes,
            "slots": slots, "fingerprint": fingerprint,
            "version": inv.get("inventory_version")}


def slot_config_fingerprint(slot, box, zone):
    return hash_obj({
        "slot_id": slot["slot_id"],
        "box_id": box["box_id"],
        "zone_id": zone["zone_id"],
        "slot_status": slot["status"],
        "capacity_mm": slot["capacity_mm"],
        "box_status": box["status"],
        "box_inspected": box["inspected"],
        "box_linings": sorted(box["linings"]),
        "zone_available": zone["available"],
        "zone_inspected": zone["inspected"],
    })


def dimensions_fit(item, slot):
    iw, ih = [float(x) for x in item.get("dimensions_mm", [0, 0])]
    sw, sh = slot["capacity_mm"]
    if iw <= sw and ih <= sh:
        return True
    # A signed physical object may be presented in the other orientation; the
    # placement record remains authoritative for its measured dimensions.
    if item.get("allow_rotation", True) and iw <= sh and ih <= sw:
        return True
    return False


def list_candidates(item, norm, blocked_slots):
    """All currently legal (item, slot) candidates, ignoring series separation."""
    out = []
    required_linings = list(item.get("required_lining_ids") or ["LIN-STANDARD"])
    allowed_boxes = item.get("allowed_box_ids")
    allowed_zones = item.get("allowed_zone_ids")

    for box in norm["boxes"].values():
        bid = box["box_id"]
        zone = norm["zones"].get(box["zone_id"])
        if zone is None:
            continue
        if not zone.get("available", True) or not zone.get("inspected", True):
            continue
        if not box.get("inspected", True) or box.get("status") != "open":
            continue
        if allowed_boxes and bid not in allowed_boxes:
            continue
        if allowed_zones and box["zone_id"] not in allowed_zones:
            continue
        if not all(lining in box.get("linings", []) for lining in required_linings):
            continue
        for slot in norm["slots"].values():
            sid = slot["slot_id"]
            if slot["box_id"] != bid:
                continue
            if slot["status"] != "available":
                continue
            if slot.get("occupied_by") or sid in blocked_slots:
                continue
            if not dimensions_fit(item, slot):
                continue
            fp = slot_config_fingerprint(slot, box, zone)
            out.append({
                "piece_id": item["piece_id"],
                "slot_id": sid,
                "box_id": bid,
                "box_name": box["name"],
                "zone_id": zone["zone_id"],
                "zone_name": zone["name"],
                "lining_id": next((l for l in required_linings
                                   if l in box["linings"]), required_linings[0]),
                "slot_fingerprint": fp,
            })
    return out


def _feasible_zone_matching(items, candidates_by_item):
    """Return whether every item can get a distinct zone (series rule)."""
    by_series = {}
    for it in items:
        by_series.setdefault(it.get("series_id"), []).append(it["piece_id"])
    conflicts = []
    for series_id, pids in sorted(by_series.items(), key=lambda x: str(x[0])):
        zones_by_pid = {pid: sorted({c["zone_id"] for c in
                                    candidates_by_item.get(pid, [])})
                        for pid in pids}
        # Tiny bipartite matching: item -> fire zone.
        match_zone = {}

        def augment(pid, seen):
            for zid in zones_by_pid[pid]:
                if zid in seen:
                    continue
                seen.add(zid)
                if zid not in match_zone or augment(match_zone[zid], seen):
                    match_zone[zid] = pid
                    return True
            return False

        ok = all(augment(pid, set()) for pid in pids)
        if not ok:
            conflicts.append({
                "series_id": series_id,
                "pieces": pids,
                "allowed_zones": zones_by_pid,
                "rule": "same backup album series must occupy different "
                        "fire-separated zones",
            })
    return conflicts


def diagnose(items, norm, blocked_slots):
    item_diag = []
    candidates_by_item = {}
    for it in items:
        cands = list_candidates(it, norm, blocked_slots)
        candidates_by_item[it["piece_id"]] = cands
        reasons = []
        if not cands:
            # Aggregate the first failed gate for an actionable explanation.
            required = it.get("required_lining_ids") or ["LIN-STANDARD"]
            if it.get("allowed_box_ids"):
                reasons.append("case/source permits only boxes %s"
                               % it["allowed_box_ids"])
            lining_boxes = [b["box_id"] for b in norm["boxes"].values()
                            if all(l in b.get("linings", []) for l in required)]
            if not lining_boxes:
                reasons.append("no inspected open box is equipped with %s"
                               % required)
            closed = [b["box_id"] for b in norm["boxes"].values()
                      if not b.get("inspected", True) or b.get("status") != "open"]
            if closed:
                reasons.append("closed/uninspected boxes: %s" % closed)
            unavailable_zones = [zid for zid, z in norm["zones"].items()
                                 if not z.get("available", True)]
            if unavailable_zones:
                reasons.append("unavailable zones: %s" % unavailable_zones)
            reasons.append("all matching slots are occupied, closed or too small")
        item_diag.append({"piece_id": it["piece_id"],
                          "series_id": it.get("series_id"),
                          "candidate_count": len(cands),
                          "candidate_slots": [c["slot_id"] for c in cands],
                          "exclusion_notes": reasons})
    series_conflicts = _feasible_zone_matching(items, candidates_by_item)
    # Plain unique-slot cardinality check (separate from the zone rule).
    slot_match = {}

    def augment_slot(pid, seen):
        for cand in candidates_by_item.get(pid, []):
            sid = cand["slot_id"]
            if sid in seen:
                continue
            seen.add(sid)
            if sid not in slot_match or augment_slot(slot_match[sid], seen):
                slot_match[sid] = pid
                return True
        return False

    slot_assignment_possible = all(
        augment_slot(it["piece_id"], set()) for it in items)
    codes = []
    if any(d["candidate_count"] == 0 for d in item_diag):
        codes.append("no_legal_slot")
    if not slot_assignment_possible:
        codes.append("no_unique_slot_assignment")
    if series_conflicts:
        codes.append("same_series_zone_separation_impossible")
    message = "no cabinet plan satisfies the batch constraints"
    if series_conflicts and not any(d["candidate_count"] == 0
                                    for d in item_diag):
        message = ("same-series backups cannot be separated into different "
                   "fire zones under the lining/permission restrictions")
    return {"reason_codes": codes, "message": message,
            "item_diagnostics": item_diag,
            "series_conflicts": series_conflicts}


def solve_assignment(items, inventory, occupancy=None, reservations=None):
    """Find one complete assignment.

    Returns ``(assignments, None)`` or ``(None, diagnostics)``.  The search is
    a small MRV backtrack over unique slots and distinct per-series zones.
    """
    norm = normalize_inventory(inventory)
    blocked = set(occupancy or {})
    for res in (reservations or {}).values():
        if isinstance(res, dict) and res.get("status", "active") == "active":
            blocked.update(res.get("slot_ids", []))

    candidates_by_item = {it["piece_id"]: list_candidates(it, norm, blocked)
                          for it in items}
    order = sorted(items,
                   key=lambda it: (len(candidates_by_item[it["piece_id"]]),
                                   it["piece_id"]))
    chosen = {}
    used_slots = set(blocked)
    zones_by_series = {}

    def backtrack(idx):
        if idx == len(order):
            return True
        it = order[idx]
        for cand in candidates_by_item[it["piece_id"]]:
            sid = cand["slot_id"]
            zid = cand["zone_id"]
            series_id = it.get("series_id")
            if sid in used_slots:
                continue
            if series_id and zid in zones_by_series.setdefault(series_id, set()):
                continue
            chosen[it["piece_id"]] = cand
            used_slots.add(sid)
            if series_id:
                zones_by_series[series_id].add(zid)
            if backtrack(idx + 1):
                return True
            del chosen[it["piece_id"]]
            used_slots.remove(sid)
            if series_id:
                zones_by_series[series_id].remove(zid)
                if not zones_by_series[series_id]:
                    del zones_by_series[series_id]
        return False

    if backtrack(0):
        return [dict(chosen[it["piece_id"]],
                     protected_item_id=it.get("protected_item_id"),
                     series_id=it.get("series_id"),
                     dimensions_mm=it.get("dimensions_mm"),
                     repair_labels=it.get("repair_labels", []))
                for it in items], None
    return None, diagnose(items, norm, blocked)


def plan_for_gate(gate, inventory, occupancy=None, reservations=None,
                  state_version=0, strategy=STRATEGY_ISOLATED, now=None):
    if gate.get("status") != "ready":
        raise GateNotReady(gate)
    items = gate["accepted"]
    assignments, diagnostics = solve_assignment(
        items, inventory, occupancy=occupancy, reservations=reservations)
    if assignments is None:
        raise NoFeasiblePlan(diagnostics["message"], diagnostics)
    plan = {
        "format": SCHEMA_PLAN,
        "plan_id": new_id("PLAN"),
        "work_order_id": gate["work_order_id"],
        "request_sha256": gate["request_sha256"],
        "strategy": strategy,
        "created_at": now_iso(now),
        "state_version_base": state_version,
        "inventory_version": normalize_inventory(inventory)["version"],
        "inventory_fingerprint": normalize_inventory(inventory)["fingerprint"],
        "assignments": assignments,
        "gate_summary": {"accepted": len(items),
                         "held": len(gate.get("held", []))},
    }
    plan["plan_sha256"] = hash_obj({k: v for k, v in plan.items()
                                   if k != "plan_sha256"})
    return plan


# ---------------------------------------------------------------------------
# Verification/handover/placement gate
# ---------------------------------------------------------------------------

def _intersect_constraints(*lists):
    lists = [x for x in lists if x]
    if not lists:
        return None
    result = list(lists[0])
    for extra in lists[1:]:
        result = [x for x in result if x in extra]
    return result


def evaluate_work_order(work_order, review, handover, placement=None,
                        sheet=None, sheet_dir=None, manifest_valid=True):
    """Cross-check ordinary review, handover set and placement result.

    The returned gate contains exactly the allocation-ready items and the
    items that must remain on the verification bench with machine-readable
    hold reasons.
    """
    work_order_id = work_order.get("work_order_id") or handover.get("handover_id") \
        or "WORK-ORDER"
    held = []
    accepted = []

    review_pieces = {p.get("piece_id"): p for p in review.get("pieces", [])}
    placement_by = {f.get("piece_id"): f
                   for f in (placement or {}).get("findings", [])}
    placement_sig_ok = verify_placement(placement) if placement else None
    if placement and placement.get("signature_hex") and not placement_sig_ok:
        held.append({"piece_id": None, "reason_code": PLACEMENT_SIGNATURE_INVALID,
                     "reason": "落位验版结果签名/哈希校验失败"})

    handover_rows = {}
    for group in handover.get("protected_items", []):
        pids = group.get("piece_ids") or [group.get("protected_item_id")]
        for pid in pids:
            if pid in handover_rows:
                held.append({"piece_id": pid,
                             "reason_code": DUPLICATE_HANDOVER_PIECE,
                             "reason": "交接单把同一片重复归入多个保护件/册系"})
            handover_rows[pid] = group

    summary_manifest_valid = review.get("summary", {}).get(
        "manifest_signature_valid", True)
    manifest_ok = bool(manifest_valid and summary_manifest_valid)

    sheet_pieces = (sheet or {}).get("pieces", [])
    submitted_ids = []
    constraints_by_piece = work_order.get("item_constraints", {}) or {}

    for sp in sheet_pieces:
        pid = sp.get("id") or os.path.splitext(os.path.basename(sp.get("png", "")))[0]
        submitted_ids.append(pid)
        rel_path = sp.get("png")
        path = rel_path
        if path and not os.path.isabs(path) and sheet_dir:
            path = os.path.join(sheet_dir, path)

        def hold(code, reason, **extra):
            row = {"piece_id": pid, "reason_code": code, "reason": reason}
            row.update(extra)
            held.append(row)

        if not path or not os.path.exists(path):
            hold(MISSING_PIECE, "工单列明的片件缺失，无法交柜")
            continue
        try:
            current_hash = file_sha256(path)
        except OSError as exc:
            hold(MISSING_PIECE, "片件不可读: %s" % exc)
            continue

        rp = review_pieces.get(pid)
        if rp is None:
            hold(SOURCE_UNRESOLVED, "普通验版报告中没有该片结果，须照普通入口复验")
            continue
        if rp.get("source_sha256") and rp["source_sha256"] != current_hash:
            hold(VERIFICATION_STALE,
                 "验版后该片被翻面/重裁或文件已变；以本次签过的实物重新走普通验版入口",
                 expected_sha256=rp.get("source_sha256"),
                 current_sha256=current_hash)
            continue
        if not manifest_ok:
            hold(MANIFEST_INVALID, "签版清单签名未通过，不能据此归回册与版")
            continue
        if rp.get("verdict") != "attributed" or len(rp.get("attribution", [])) != 1:
            hold(SOURCE_UNRESOLVED,
                 "验版结论为 %s；看不出确切版次来源，不得猜版"
                 % rp.get("verdict"),
                 verdict=rp.get("verdict"),
                 needs_another_sample=rp.get("needs_another_sample", False))
            continue

        conf = rp["attribution"][0]
        comp = conf.get("comp")
        edition = conf.get("edition")
        if comp is None or edition is None or not rp.get("original_range"):
            hold(SOURCE_UNRESOLVED, "已归因但缺少签版坐标/落位范围")
            continue

        pf = placement_by.get(pid)
        if pf is None:
            hold(PLACEMENT_MISSING, "缺少该片的落位验版结果（尺寸/受潮修补标签来源）")
            continue
        if pf.get("object_sha256") and pf["object_sha256"] != current_hash:
            hold(PLACEMENT_OBJECT_MISMATCH,
                 "落位结果绑定的实物哈希与当前片件不一致；重裁/翻面后须重新落位签认")
            continue

        row = handover_rows.get(pid)
        if row is None:
            hold(HANDOVER_MISSING, "库藏方成套交接单没有该片对应的不可拆保护件/册系声明")
            continue

        declared_source = row.get("declared_source", {}) or {}
        conflict_fields = []
        if declared_source.get("comp") is not None and \
                int(declared_source["comp"]) != int(comp):
            conflict_fields.append("comp handover=%s verified=%s"
                                   % (declared_source["comp"], comp))
        if declared_source.get("edition") is not None and \
                int(declared_source["edition"]) != int(edition):
            conflict_fields.append("edition handover=%s verified=%s"
                                   % (declared_source["edition"], edition))
        if declared_source.get("issuance") and review.get("issuance"):
            d_iss = os.path.normpath(str(declared_source["issuance"]))
            r_iss = os.path.normpath(str(review["issuance"]))
            if os.path.basename(d_iss) != os.path.basename(r_iss) and \
                    d_iss != r_iss:
                conflict_fields.append("issuance handover=%s review=%s"
                                       % (declared_source["issuance"],
                                          review["issuance"]))
        if conflict_fields:
            hold(DECLARATION_CONFLICT,
                 "验源与所需备份/成套声明冲突: " + "; ".join(conflict_fields),
                 verified_source={"comp": comp, "edition": edition},
                 declared_source=declared_source,
                 series_id=row.get("series_id"))
            continue

        constraints = constraints_by_piece.get(pid, {}) or {}
        allowed_boxes = _intersect_constraints(
            pf.get("allowed_box_ids"), row.get("allowed_box_ids"),
            constraints.get("allowed_box_ids"))
        allowed_zones = _intersect_constraints(
            pf.get("allowed_zone_ids"), row.get("allowed_zone_ids"),
            constraints.get("allowed_zone_ids"))
        required_linings = list(pf.get("required_lining_ids") or [])
        if pf.get("required_lining_id"):
            required_linings.append(pf["required_lining_id"])
        for lining in constraints.get("required_lining_ids", []):
            if lining not in required_linings:
                required_linings.append(lining)

        accepted.append({
            "piece_id": pid,
            "name": pf.get("title") or row.get("title") or pid,
            "protected_item_id": row["protected_item_id"],
            "protected_item_title": row.get("title"),
            "series_id": row["series_id"],
            "series_name": (handover.get("series", {})
                            .get(row["series_id"], {})
                            .get("name", row["series_id"])),
            "backup_role": row.get("backup_role"),
            "indivisible_protected_item": bool(row.get("indivisible", True)),
            "dimensions_mm": pf.get("dimensions_mm")
                             or [rp.get("size", [0, 0])[0],
                                rp.get("size", [0, 0])[1]],
            "repair_labels": list(pf.get("repair_labels", [])),
            "required_lining_ids": sorted(set(required_linings) or ["LIN-STANDARD"]),
            "allowed_box_ids": allowed_boxes,
            "allowed_zone_ids": allowed_zones,
            "constraint_reasons": {
                "placement": pf.get("lining_basis"),
                "case": constraints.get("reason"),
                "handover": row.get("separation"),
            },
            "verified_source": {
                "issuance": review.get("issuance"),
                "comp": comp,
                "edition": edition,
                "original_range": rp.get("original_range"),
                "received_size": rp.get("size"),
                "source_sha256": rp.get("source_sha256"),
                "manifest_signature_valid": manifest_ok,
            },
            "placement_at": pf.get("placed_at"),
        })

    # A complete handover set may list pieces that were never put on the
    # work-order sheet; that is exactly "缺任何一片".
    for pid, row in handover_rows.items():
        if pid not in submitted_ids:
            held.append({
                "piece_id": pid,
                "reason_code": MISSING_PIECE,
                "reason": "成套交接单要求的片件未出现在本工单中，保护件不完整",
                "protected_item_id": row.get("protected_item_id"),
                "series_id": row.get("series_id"),
            })

    request_body = {
        "work_order_id": work_order_id,
        "sheet": sheet,
        "review_sha256": hash_obj(review),
        "handover_sha256": hash_obj(handover),
        "placement_sha256": hash_obj(placement) if placement else None,
        "item_constraints": constraints_by_piece,
        "submitted_ids": submitted_ids,
    }
    gate = {
        "format": SCHEMA_GATE,
        "work_order_id": work_order_id,
        "status": "ready" if not held and accepted else "held",
        "accepted": accepted,
        "held": held,
        "placement_signature_valid": placement_sig_ok,
        "request_sha256": hash_obj(request_body),
        "evaluated_at": now_iso(work_order.get("evaluated_at")),
    }
    return gate


# ---------------------------------------------------------------------------
# In-memory transaction ledger + receipt recovery
# ---------------------------------------------------------------------------

class VaultLedger:
    """Thread-safe slot ledger.

    Confirmed receipts are the source of truth.  ``replay`` (constructing a
    ledger from an inventory plus its receipt list) reconstructs occupancy
    without moving any physical piece.
    """

    def __init__(self, inventory, receipts=None, operator="库管", now=None):
        self.inventory = copy.deepcopy(inventory or {})
        self.norm = normalize_inventory(self.inventory)
        self.operator = operator
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.lock = threading.RLock()
        self.state_version = 0
        self.occupancy = {}
        self.reservations = {}
        self.receipts = []
        self.work_orders = {}
        self.events = []
        self._seed_inventory_occupancy()
        for receipt in receipts or []:
            self._apply_receipt(receipt)
            self.receipts.append(copy.deepcopy(receipt))

    def now_dt(self):
        value = self._now()
        if isinstance(value, str):
            return parse_iso(value)
        return value

    def now_iso(self):
        return now_iso(self.now_dt())

    def _event(self, kind, **payload):
        event = {"seq": len(self.events) + 1, "at": self.now_iso(),
                 "kind": kind}
        event.update(payload)
        self.events.append(event)
        return event

    def _seed_inventory_occupancy(self):
        for sid, slot in self.norm["slots"].items():
            if slot.get("occupied_by"):
                self.occupancy[sid] = {
                    "slot_id": sid,
                    "occupant": slot["occupied_by"],
                    "item_id": slot.get("occupied_item_id"),
                    "work_order_id": slot.get("occupied_work_order_id") or "INVENTORY",
                    "receipt_id": slot.get("occupied_receipt_id") or "INVENTORY-SEED",
                    "source": "warehouse_inventory",
                }

    def _apply_receipt(self, receipt):
        if receipt.get("status") != "confirmed":
            return
        for a in receipt.get("assignments", []):
            self.occupancy[a["slot_id"]] = {
                "slot_id": a["slot_id"],
                "receipt_id": receipt["receipt_id"],
                "work_order_id": receipt["work_order_id"],
                "item_id": a["piece_id"],
                "protected_item_id": a.get("protected_item_id"),
                "series_id": a.get("series_id"),
                "source": "confirmed_receipt",
            }
        self.work_orders[receipt["work_order_id"]] = copy.deepcopy(receipt)
        self.state_version = max(self.state_version,
                                 int(receipt.get("state_version_after", 0) or 0))

    def plan(self, gate, strategy=STRATEGY_ISOLATED):
        return plan_for_gate(gate, self.inventory, self.occupancy,
                             self.reservations,
                             state_version=self.state_version,
                             strategy=strategy, now=self.now_dt())

    def _active_reservation_for_slot(self, sid):
        now = self.now_dt()
        for rid, res in self.reservations.items():
            if res.get("status") != "active":
                continue
            expires = parse_iso(res["expires_at"])
            if expires <= now:
                continue
            if sid in res.get("slot_ids", []):
                return rid
        return None

    def _reconcile_assignment(self, a):
        sid = a["slot_id"]
        if sid in self.occupancy:
            claim = self.occupancy[sid]
            raise SlotConflict(sid, "occupied by %s/%s"
                               % (claim.get("receipt_id"),
                                  claim.get("work_order_id")))
        rid = self._active_reservation_for_slot(sid)
        if rid:
            raise SlotConflict(sid, "held by reservation %s" % rid)
        slot = self.norm["slots"].get(sid)
        box = self.norm["boxes"].get(a["box_id"])
        zone = self.norm["zones"].get(a["zone_id"])
        if not slot or not box or not zone:
            raise ReconcileConflict([{"slot_id": sid,
                                     "problem": "slot/box/zone missing"}])
        current_fp = slot_config_fingerprint(slot, box, zone)
        if current_fp != a.get("slot_fingerprint"):
            raise ReconcileConflict([{
                "slot_id": sid,
                "problem": "box position/configuration changed since plan",
                "base_fingerprint": a.get("slot_fingerprint"),
                "current_fingerprint": current_fp,
            }])

    def reserve(self, plan, ttl_seconds=300):
        with self.lock:
            rid = new_id("RSV")
            slot_ids = []
            for a in plan["assignments"]:
                self._reconcile_assignment(a)
                slot_ids.append(a["slot_id"])
            created = self.now_dt()
            expires = datetime.fromtimestamp(
                created.timestamp() + ttl_seconds, tz=timezone.utc)
            reservation = {
                "reservation_id": rid,
                "plan_id": plan["plan_id"],
                "work_order_id": plan["work_order_id"],
                "request_sha256": plan["request_sha256"],
                "strategy": STRATEGY_EAGER,
                "inventory_version": plan.get("inventory_version"),
                "inventory_fingerprint": plan.get("inventory_fingerprint"),
                "slot_ids": slot_ids,
                "assignments": copy.deepcopy(plan["assignments"]),
                "created_at": now_iso(created),
                "expires_at": now_iso(expires),
                "ttl_seconds": ttl_seconds,
                "status": "active",
            }
            self.reservations[rid] = reservation
            self.state_version += 1
            self._event("reservation_created", reservation_id=rid,
                        work_order_id=plan["work_order_id"],
                        slot_ids=slot_ids)
            return copy.deepcopy(reservation)

    def release_reservation(self, reservation_id, reason="released_before_signing"):
        with self.lock:
            res = self.reservations.pop(reservation_id, None)
            if res is None:
                raise ReservationError("unknown reservation %s" % reservation_id)
            self.state_version += 1
            self._event("reservation_released", reservation_id=reservation_id,
                        work_order_id=res.get("work_order_id"), reason=reason)
            return copy.deepcopy(res)

    def _make_receipt(self, plan, strategy, signer=None, operator=None):
        self.state_version += 1
        receipt = {
            "format": SCHEMA_RECEIPT,
            "receipt_id": new_id("RCV"),
            "work_order_id": plan["work_order_id"],
            "idempotency_key": "%s:%s" % (plan["work_order_id"],
                                          plan["request_sha256"][:16]),
            "request_sha256": plan["request_sha256"],
            "plan_id": plan["plan_id"],
            "strategy": strategy,
            "status": "confirmed",
            "operator": operator or self.operator,
            "confirmed_at": self.now_iso(),
            "inventory_version": plan.get("inventory_version"),
            "state_version_after": self.state_version,
            "assignments": copy.deepcopy(plan["assignments"]),
        }
        receipt["receipt_sha256"] = hash_obj(
            {k: v for k, v in receipt.items() if k != "receipt_sha256"})
        if signer is not None:
            seed = signer[0]
            sign_receipt(receipt, seed)
        return receipt

    def _commit_receipt(self, receipt):
        self.receipts.append(copy.deepcopy(receipt))
        self._apply_receipt(receipt)
        self._event("signing_confirmed", receipt_id=receipt["receipt_id"],
                    work_order_id=receipt["work_order_id"],
                    strategy=receipt["strategy"],
                    slots=[a["slot_id"] for a in receipt["assignments"]])
        return copy.deepcopy(receipt)

    def confirm_reservation(self, reservation_id, gate=None, signer=None):
        with self.lock:
            res = self.reservations.get(reservation_id)
            if res is None:
                raise ReservationError("unknown reservation %s" % reservation_id)
            if parse_iso(res["expires_at"]) <= self.now_dt():
                self.reservations.pop(reservation_id, None)
                self._event("reservation_expired", reservation_id=reservation_id)
                raise ReservationError("reservation %s expired" % reservation_id)
            if gate is not None and gate.get("request_sha256") != res["request_sha256"]:
                raise ReservationError("gate request does not match reservation")
            # Re-run the slot reconciliation at the actual confirmation moment.
            for a in res["assignments"]:
                sid = a["slot_id"]
                if sid in self.occupancy:
                    raise SlotConflict(sid, "occupied while reserving")
            plan_like = {
                "plan_id": res["plan_id"],
                "work_order_id": res["work_order_id"],
                "request_sha256": res["request_sha256"],
                "inventory_version": res.get("inventory_version"),
                "inventory_fingerprint": res.get("inventory_fingerprint"),
                "assignments": res["assignments"],
            }
            receipt = self._make_receipt(plan_like, STRATEGY_EAGER,
                                         signer=signer)
            self.reservations.pop(reservation_id, None)
            return self._commit_receipt(receipt)

    def commit_isolated(self, plan, gate=None, signer=None):
        """Optimistic one-shot reconcile/commit for the snapshot strategy."""
        with self.lock:
            wo = plan["work_order_id"]
            existing = self.work_orders.get(wo)
            if existing is not None:
                if existing.get("request_sha256") == plan["request_sha256"]:
                    self._event("duplicate_work_order_readback",
                                work_order_id=wo,
                                receipt_id=existing["receipt_id"])
                    return copy.deepcopy(existing), True
                raise DuplicateWorkOrder(
                    "work order %s already confirmed with a different request" % wo)
            conflicts = []
            for a in plan["assignments"]:
                try:
                    self._reconcile_assignment(a)
                except SlotConflict as exc:
                    conflicts.append({"slot_id": exc.slot_id,
                                      "problem": str(exc.detail)})
                except ReconcileConflict as exc:
                    conflicts.extend(exc.conflicts)
            if conflicts:
                self._event("plan_reconcile_failed", work_order_id=wo,
                            plan_id=plan["plan_id"], conflicts=conflicts)
                raise ReconcileConflict(conflicts)
            receipt = self._make_receipt(plan, STRATEGY_ISOLATED, signer=signer)
            return self._commit_receipt(receipt), False

    def submit_eager(self, gate, signer=None, ttl_seconds=300):
        """Convenience: plan -> reserve -> final rights check -> confirm."""
        plan = self.plan(gate, strategy=STRATEGY_EAGER)
        reservation = self.reserve(plan, ttl_seconds=ttl_seconds)
        try:
            return self.confirm_reservation(reservation["reservation_id"],
                                            gate=gate, signer=signer), plan
        except Exception:
            self.release_reservation(reservation["reservation_id"],
                                     reason="confirmation_failed")
            raise

    def readback(self, work_order_id):
        with self.lock:
            receipt = self.work_orders.get(work_order_id)
            return copy.deepcopy(receipt) if receipt else None

    def state_snapshot(self):
        with self.lock:
            return {
                "format": SCHEMA_STATE,
                "state_version": self.state_version,
                "occupancy": copy.deepcopy(self.occupancy),
                "reservations": copy.deepcopy(self.reservations),
                "work_orders": sorted(self.work_orders),
                "receipt_count": len(self.receipts),
                "events": copy.deepcopy(self.events),
            }


# ---------------------------------------------------------------------------
# File-backed store used by the command-line entry point
# ---------------------------------------------------------------------------

class FileVault:
    def __init__(self, store_dir, inventory, operator="库管"):
        self.dir = Path(store_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.inventory = inventory
        self.operator = operator
        self.receipts_path = self.dir / "signing_receipts.jsonl"
        self.state_path = self.dir / "vault_state.json"
        self.events_path = self.dir / "audit_events.jsonl"
        receipts = read_jsonl(self.receipts_path)
        self.ledger = VaultLedger(inventory, receipts=receipts,
                                   operator=operator)
        self._load_active_reservations()

    def _load_active_reservations(self):
        """Restore short-lived tentative holds from the state snapshot.

        Confirmed occupancy is always rebuilt from ``signing_receipts.jsonl``;
        reservations are not receipts and are only restored while unexpired so
        the separate ``reserve`` and ``confirm`` CLI invocations can cooperate.
        """
        if not self.state_path.exists():
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        now = self.ledger.now_dt()
        for rid, res in (state.get("reservations") or {}).items():
            if not isinstance(res, dict) or res.get("status") != "active":
                continue
            try:
                expired = parse_iso(res.get("expires_at")) <= now
            except (TypeError, ValueError):
                expired = False
            if not expired:
                self.ledger.reservations[rid] = res
        self.ledger.state_version = max(
            self.ledger.state_version, int(state.get("state_version", 0) or 0))

    def _log_event(self, event):
        append_jsonl(self.events_path, event)

    def save_state(self):
        write_json_atomic(self.state_path, self.ledger.state_snapshot())

    def _persist_receipt(self, receipt):
        append_jsonl(self.receipts_path, receipt)
        self.save_state()
        self._log_event({"at": receipt["confirmed_at"],
                         "kind": "receipt_persisted",
                         "receipt_id": receipt["receipt_id"],
                         "work_order_id": receipt["work_order_id"]})

    def submit(self, gate, strategy=STRATEGY_ISOLATED, signer=None,
               ttl_seconds=300):
        wo = gate["work_order_id"]
        existing = self.ledger.readback(wo)
        if existing is not None:
            if existing.get("request_sha256") == gate["request_sha256"]:
                event = self.ledger._event(
                    "duplicate_work_order_replayed_from_receipt",
                    work_order_id=wo, receipt_id=existing["receipt_id"])
                self._log_event(event)
                self.save_state()
                return existing, True, None
            raise DuplicateWorkOrder("work order %s already confirmed" % wo)

        if strategy == STRATEGY_EAGER:
            receipt, plan = self.ledger.submit_eager(
                gate, signer=signer, ttl_seconds=ttl_seconds)
        else:
            plan = self.ledger.plan(gate, strategy=STRATEGY_ISOLATED)
            receipt, _replayed = self.ledger.commit_isolated(
                plan, gate=gate, signer=signer)
        self._persist_receipt(receipt)
        return receipt, False, plan

    def reserve(self, gate, ttl_seconds=300):
        plan = self.ledger.plan(gate, strategy=STRATEGY_EAGER)
        reservation = self.ledger.reserve(plan, ttl_seconds=ttl_seconds)
        self.save_state()
        self._log_event(self.ledger.events[-1])
        return reservation, plan

    def confirm(self, reservation_id, gate=None, signer=None):
        receipt = self.ledger.confirm_reservation(reservation_id, gate=gate,
                                                 signer=signer)
        self._persist_receipt(receipt)
        return receipt

    def release(self, reservation_id, reason="released"):
        res = self.ledger.release_reservation(reservation_id, reason=reason)
        self.save_state()
        self._log_event(self.ledger.events[-1])
        return res

    def readback(self, work_order_id):
        return self.ledger.readback(work_order_id)

    def recover(self):
        receipts = read_jsonl(self.receipts_path)
        rebuilt = VaultLedger(self.inventory, receipts=receipts,
                               operator=self.operator)
        report = {
            "store_dir": str(self.dir),
            "receipts_read": len(receipts),
            "receipt_signatures_valid": [verify_receipt(r) for r in receipts],
            "rebuilt_state": rebuilt.state_snapshot(),
            "rebuilt_occupancy": rebuilt.occupancy,
        }
        write_json_atomic(self.state_path, rebuilt.state_snapshot())
        return report
