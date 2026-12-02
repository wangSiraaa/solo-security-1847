# PlateDoc — 画册来源凭单的发行制样与证据复核

A self-contained, dependency-free toolkit for a fictional teaching-plate studio
(教学纹样发行社). It provides local entry points matching the brief:

| Entry point | Role | File |
|---|---|---|
| **发行制样** (issuance / sample production) | publisher issues signed editions and prints plates | `issued.py` |
| **证据复核** (evidence review) | commissioned inspector attributes loose pieces / reprints | `verify.py` |
| **消防隔柜** (fire cabinet) | handover/placement gate, zone/lining allocation, reservations and signed receipts | `fire_cabinet.py` |

An additional helper, `framer.py`, plays the **装帧师** (framer) who cuts pieces
with an ordinary image tool and assembles a *swap sheet* (换页清单).
`fire_demo.py` runs the cabinet story end to end.

Everything is pure Python 3 standard library (a hand-written PNG codec and a
hand-written Ed25519). No numpy/Pillow/OpenCV needed. Outputs are plain
8-bit RGB PNGs (chunks `IHDR/IDAT/IEND` only) that open in ImageMagick, GIMP,
libpng, browsers, etc.

## Quick start

```bash
# 1) 发行制样: issue a run (signed manifest + plate PNGs)
python3 issued.py --out out/issuance --editions 0,1,2,3,4,5

# 2) 装帧师: cut two pieces from two different editions into one swap sheet
python3 framer.py --issuance out/issuance --out out/swap

# 3) 证据复核: attribute / localise / ask-for-another-sample, reprint
python3 verify.py --issuance out/issuance \
                  --sheet out/swap/swap_sheet.json \
                  --out out/review --reprint

# full end-to-end demo (issuance → framer → review → adversarial → reissue)
python3 run_scenario.py

# fire-separated cabinet layer (gate → allocation → reservation/receipt → recovery)
python3 fire_demo.py
python3 test_fire_vault.py

# self-checking test suite
python3 test_platedoc.py
```

## What the publisher publishes

```
out/issuance/
  layout_spec.json         public geometry (no secrets)
  edition_manifest.json    per-edition tile maps (mark positions)
  edition_manifest.sig     Ed25519 signature over canonical manifest JSON
  publisher_pubkey.hex     publisher public key
  plates/plate_c{c}_e{e}.png   approved-edition plates (plain RGB PNG)
  plates/plates.sha256     hashes of approved plates
  SAMPLE_INSTRUCTIONS.txt  where an inspector may cut (public text, NOT in PNG)
  ISSUE_REPORT.json        summary + checks
```

A verifier needs only **(a) the public layout spec** and **(b) the signed
edition manifest** — exactly the brief's "公开版式说明与发行方签过的版次清单".

## Design

### Edition marks that survive rotation, scaling and colour merging

Each edition plants small square marks. A mark is an **8×8 grid of 4-px cells**
= one 32-px block, with three distinct corner **anchors**:

```
red(0,0)  ....  green(7,0)
   |   data cells  |
blue(0,7)  ....  light(7,7)
```

* The three anchor colours are far apart (L∞ ≥ 128), so **low-bit colour
  merging down to 2 bits/channel** cannot collapse them (1 bit is below the
  information floor and is documented as out of tolerance).
* The red→green and red→blue vectors, divided by 7 cells, form an **oriented
  cell basis**. A right-angle rotation rotates both vectors by the same rigid
  matrix; an integer nearest-neighbour zoom scales both by the same integer.
  So sampling cell *(i,j)* at `red + i·ex + j·ey` in *piece* pixels recovers
  the payload **whatever the rotation or integer scale** — no need to know the
  transform beforehand.
* Payload: `comp(4) | edition(6) | tile_index(12) | crc16(16)` (38 bits in 60
  data cells). The CRC-16 rejects damaged/merged reads, so the verifier never
  reports a corrupted mark as valid.

### Repeated patterns across editions

A *composition* (comp 0/1/2) has **fixed geometry and palette**; every edition
of that composition is **pixel-identical except for its marks**. This is the
"同一构图在各版反复出现 / 重复纹样" case: *the artwork cannot name an edition —
only a readable mark can.* Edition mark positions use a 3×3 lattice-phase
scheme, so editions of one composition have **pairwise-disjoint mark blocks**,
which lets a protected/ambiguous piece point at exactly which block to cut next.

### Protected colour-discrimination regions ("不能标的位置")

Some rectangles are fixed colour-teaching patches (subtle adjacent pairs). Their
values are **supplied by the publication spec** (`spec_default.json`) and must
never change within a run. Marks are **never placed on or next to** them, and
the protected colours are kept far (> tolerance) from every mark colour so a
protected pixel cannot be misread as an anchor or data cell.

### Localisation

From the decoded marks' block registry positions, an affine map
`original = A·piece + b` is fitted (A inverts both the rotation and the integer
zoom). It locates the whole piece's rectangle in the original plate to
**pixel accuracy** (verified 0-px error across all transforms in the tests).
For a protected piece (no marks allowed) the composition is fixed from the
palette and the approximate protected rectangle is reported from the public
geometry.

### Honest conclusions

The verifier's verdicts are:

* `attributed` — exactly one signed edition is proved by CRC-valid marks; it
  reports the edition and the original range, and (with `--reprint`) re-prints
  the clear illustration **from that edition's original plate** (pixel-exact).
* `undecidable` — no readable mark; it **does not** pick "the most similar"
  edition. It reports the composition (if fixable), an approximate range (for
  protected pieces), and **which block(s) to cut** to resolve the edition.
* `ambiguous_multiple_editions` — marks from two editions in one piece; request
  a clean sample.

## Reissue (只改保护范围)

Change **only** the protected scope/values in a spec and re-issue. The layout
and mark scheme are unchanged; the new print holds only the new fixed values
(with zero old-colour residue). See `spec_reissue.json` and
`run_scenario.py` steps 6–7.

```bash
python3 issued.py --out out/reissue --spec spec_reissue.json --editions 0,1,2,3
```

## Fire-separated cabinet layer (消防隔柜 / 备份分柜)

The verification room now has a cabinet workflow on top of the unchanged
`verify.py` entry point.  Image attribution still comes only from the signed
manifest and actual-cut verification; the new layer never guesses an edition.

`platedoc/firevault.py` is the dependency-free allocation/transaction engine;
`fire_cabinet.py` is its command entry point; `fire_demo.py` builds real
PlateDoc pieces, runs the ordinary verifier, and demonstrates the complete
cabinet case.

### Evidence-to-cabinet gate

A work order combines four records:

| Record | Role |
|---|---|
| `review_report.json` from `verify.py` | exact signed `(comp, edition)` attribution, located range, received size, file hash |
| `library-set-handover.json` | which pieces form one indivisible protected item and which backup album series they belong to; declared source must match verification |
| `placement_*.json` | signed placed-verification result: physical dimensions, damp/repair labels, required matching lining, any case/Source box permission |
| `inventory_*.json` | custodian's inspected zones/boxes, free slots, capacities, linings and existing occupants |

The gate accepts a piece only when the file hash still matches the verification
object, the manifest signature is valid, the ordinary verdict is exactly
`attributed`, the signed placement exists and binds the same object, and the
handover source/series declaration agrees.  Otherwise the piece stays on the
verification bench with one of the machine-readable codes:

* `missing_piece` — a listed/handover piece or file is absent;
* `source_unresolved` — no CRC-valid exact edition source (including
  `undecidable` / ambiguous pieces);
* `backup_declaration_conflict` — verified source disagrees with the required
  complete-set/backup declaration;
* plus integrity guards for stale verification, placement mismatch and bad
  signatures.

### Allocation rules

The solver is a small MRV backtrack over unique slots and enforces:

1. one piece occupies exactly one slot; slot capacity and current occupancy are
   checked;
2. inspected/open boxes in available zones only;
3. a repair-label piece must use a box whose lining contains the placement's
   required lining (for example `LIN-W-DAMP` only in `BOX_W`);
4. work-order/source allow-lists are intersected with placement and handover
   constraints;
5. all pieces in one mutually-backing album series must use pairwise distinct
   fire-separated zones.

It returns the first complete deterministic plan or actionable diagnostics such
as `same_series_zone_separation_impossible` and
`no_unique_slot_assignment`.

### Two recoverable transaction paths

* **Eager reservation (`eager_reservation`)**: `reserve` briefly holds the
  proposed slots, the item-by-item gate/rights check is completed, then
  `confirm` converts the reservation into a signed receipt.  A failed or
  released reservation removes the tentative hold and does not affect the next
  case.  The CLI also exposes separate `reserve` / `confirm` / `release`
  commands; active reservations are restored from `vault_state.json`, while
  confirmed occupancy is rebuilt from receipts.
* **Isolated snapshot (`isolated_snapshot`)**: `plan` computes a scheme from a
  warehouse version without holding cells.  `submit` reconciles every requested
  slot once at commit against current occupancy, active reservations and the
  slot configuration fingerprint.  A changed/popular cell raises
  `ReconcileConflict`; the caller recomputes from the latest state.

Every confirmed work order is appended as one compact JSON object per line to
`signing_receipts.jsonl`.  Receipts include the plan assignment, request hash,
state version and an optional Ed25519 signature.  `fire_cabinet.py recover`
replays those receipts over the inventory to reconstruct occupancy.  Resending
the same work order with the same request hash performs readback/idempotent
replay of the old receipt only; it creates no second receipt and moves no piece.

### Run the cabinet demonstration

```bash
python3 fire_demo.py
python3 test_fire_vault.py

# Individual CLI steps against the generated demo case:
python3 fire_cabinet.py evaluate \
  --case out/fire_demo/cases/baseline_case.json
python3 fire_cabinet.py plan \
  --case out/fire_demo/cases/baseline_case.json \
  --out /tmp/baseline_plan.json
python3 fire_cabinet.py submit \
  --case out/fire_demo/cases/baseline_case.json \
  --store-dir out/fire_demo/vault_baseline \
  --strategy eager_reservation
python3 fire_cabinet.py readback \
  --store-dir out/fire_demo/vault_baseline \
  --work-order WO-FIRE-BASE-001
python3 fire_cabinet.py recover \
  --store-dir out/fire_demo/vault_baseline \
  --inventory out/fire_demo/inventory_baseline.json \
  --out out/fire_demo/recovered_baseline.json
```

`fire_demo.py` writes `out/fire_demo/fire_report.json` and
`FIRE_DEMO_TRANSCRIPT.txt`.  Its deterministic assertions cover the brief's
cases:

* two real, ordinarily verified `c0-e0` / `c0-e1` pieces in one backup series
  are signed into `W-01` (West) and `E-01` (East); each shares its box with
  the custodian's already-inspected 乙册系 West/East backups;
* when the recut second piece requires the West-only matched damp lining and
  the first piece is case-permitted to West only, the same-series separation
  rule makes the batch infeasible even though the piece names differ;
* keeping the original verified pieces but closing East is likewise rejected;
* readback plus an identical resend replays one receipt and leaves one receipt
  for the work order;
* two non-conflicting applications commit (`W-01/E-01`, `W-02/E-02`); two
  plans racing for `W-03` have one winner and the loser reconciles and retries
  `W-04`; an eager pair uses `W-05/E-03`; all five concurrency receipts
  recover the same occupancy.

## Framing assumptions / limits

* Transform tolerance: rotations {0,90,180,270}°, integer zoom {1×,2×,3×},
  colour merge to ≥ 2 bits/channel. Non-integer scaling, arbitrary angles or
  lossy formats are **out of scope** (documented, not silently assumed).
* A piece must show at least one *complete* mark (all three anchor corners) to
  be attributable. A rectangle that only clips half a mark is correctly treated
  as insufficient, not guessed.
* The demo plate is 1248×992 px; editions are generated deterministically from a
  fixed publisher seed, so re-runs are reproducible.

## Files

```
platedoc/
  pngcodec.py    dependency-free PNG read/write (all colour types, Adam7)
  ed25519.py     pure-Python Ed25519 (RFC 8032), self-tested
  common.py      mark palette, CRC-16, colour pool
  mark.py        38-bit payload codec + tile rendering
  detect.py      anchor detection, rotation/scale-invariant sampling, affine
  content.py     plate compositions + protected colour patches
  layout.py      mark lattice registry + signed manifest
  issue.py       stamp marks, persist approved plates
  verifylib.py   analysis engine (attribution / localisation / anti-guess)
  transforms.py  crop / 90° rotate / nearest-neighbour scale / bit merge
  iohelp.py      JSON/dir helpers + protected-colour guard
issued.py        ← 发行制样 entry point
verify.py        ← 证据复核 entry point
framer.py          装帧师 helper (cuts pieces + swap sheet)
fire_cabinet.py    ← 消防隔柜 gate / plan / reserve / receipt / recover entry
fire_demo.py       full fire-cabinet scenario + concurrency/reissue demo
test_fire_vault.py fire-cabinet solver/transaction/recovery tests
run_scenario.py    full demonstrator
test_platedoc.py   test suite (24 checks)
spec_default.json / spec_reissue.json   publication specs
platedoc/firevault.py  cabinet constraints, gate, ledger, receipts, recovery
```
