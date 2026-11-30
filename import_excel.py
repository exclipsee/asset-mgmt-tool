"""Import 'Inventory MUC.xlsx' into the app's database.

    python import_excel.py FILE                    dry run: reads everything, saves nothing
    python import_excel.py FILE --save             import into data/inventory.db (must not exist yet)
    python import_excel.py FILE --save --replace   back up data/inventory.db, then replace it

Nothing is thrown away: rows that cannot be read with certainty are imported and
flagged "check data", with the reason and the Excel sheet + row number.
"""
import argparse
import difflib
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import openpyxl
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Asset, Assignment, FollowUp, Note, Person, make_engine
from storage import DATA_DIR, INVENTORY_DB, backup_database

INVENTORY_SHEETS = {"Thinkpads": "Thinkpad", "iPhones": "iPhone", "Androids": "Android", "MBs": "MacBook"}
RETURNS_SHEET = "Returns & Buyouts"
STOCK_OWNERS = {"it office inventory", "nomea czech"}  # "Owner" values that mean "in stock"
HOME_LOCATION = "MUC"


# ---------- reading single cells ----------

def clean(value):
    """Cell -> trimmed text, or None. Also removes invisible no-break spaces."""
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value).replace("\xa0", " ")).strip()
    return text or None


def name_key(name):
    return clean(name).casefold()


def parse_serial(raw):
    """Returns (serial, extra note, problem)."""
    s = clean(raw)
    if s is None:
        return None, None, None
    m = re.fullmatch(r"TBD\s*\d*\s*\((\w{6,})\)", s, re.IGNORECASE)  # "TBD 1 (AB12CD34)"
    if m:
        return m[1].upper(), f"Serial number was written as '{s}' in Excel", None
    if re.fullmatch(r"TBD\s*\d*", s, re.IGNORECASE):
        return None, None, f"Serial number is a placeholder ('{s}')"
    m = re.fullmatch(r"(\S+)\s+(\d{2,4})", s)  # "XY12345678 256": serial + storage size
    if m:
        return m[1].upper(), f"Storage: {m[2]} GB (was written next to the serial number)", None
    if re.fullmatch(r"[A-Z0-9 ]{6,}", s, re.IGNORECASE):   # "AB 12CD34": a stray space
        return s.replace(" ", "").upper(), f"Serial number was written as '{s}' in Excel", None
    if " " in s:
        return s.upper(), None, f"Serial number contains a space ('{s}')"
    if len(s) < 6:
        return s.upper(), None, f"Serial number looks incomplete ('{s}')"
    return s.upper(), None, None


def parse_model(raw):
    model = clean(raw)
    return re.sub(r"\bgen\b", "Gen", model, flags=re.IGNORECASE) if model else None


def vague_model_problem(model):
    if model is None:
        return "No model in Excel"
    if re.match(r"\d+\s", model):
        return f"Row stands for several devices ('{model}')"
    if model.lower() in {"hardware", "phone"}:
        return f"Unspecific device ('{model}')"
    return None


def guess_category(model, default="Other"):
    m = (model or "").lower()
    if "macbook" in m or "macook" in m:
        return "MacBook"
    if "iphone" in m:
        return "iPhone"
    if "samsung" in m or "android" in m:
        return "Android"
    if any(w in m for w in ("thinkpad", "lenovo", "laptop")):
        return "Thinkpad"
    if "headphone" in m or "jabra" in m:
        return "Accessory"
    return default


def price_to_cents(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(round(value * 100))
    return None


# ---------- the import ----------

class Importer:
    def __init__(self, session):
        self.session = session
        self.people = {}            # name key -> Person
        self.by_serial = {}         # serial -> [Asset]
        self.inventory_sig = {}     # Asset -> what the inventory row said (to spot true repeats)
        self.flags = []             # (sheet, row, reason)
        self.rows = Counter()       # what happened to each Excel row
        self.source_counts = Counter()  # for the Dashboard cross-check

    def person(self, name):
        name = clean(name)
        if not name:
            return None
        key = name_key(name)
        if key not in self.people:
            self.people[key] = Person(name=name)
        return self.people[key]

    def flag(self, asset, reason, sheet, row):
        asset.needs_review = True
        text = f"{reason} [{sheet} row {row}]"
        asset.review_reason = f"{asset.review_reason}; {text}" if asset.review_reason else text
        self.flags.append((sheet, row, reason))

    def note(self, asset, text):
        asset.notes.append(Note(text=text))

    def new_asset(self, sheet, row, **fields):
        asset = Asset(source_sheet=sheet, source_row=row, **fields)
        self.session.add(asset)
        if asset.serial_number:
            self.by_serial.setdefault(asset.serial_number, []).append(asset)
        return asset

    # --- inventory sheets: one row = one device ---

    def inventory_row(self, sheet, row, cells):
        cells = list(cells) + [None] * 6
        model_raw, serial_raw, from_raw, holder_raw, status_raw, notes_raw = cells[:6]
        if all(clean(v) is None for v in (model_raw, serial_raw, holder_raw, status_raw, notes_raw)):
            self.rows["empty, skipped"] += 1   # only the pre-filled "From" column
            return
        self.source_counts["inventory rows"] += 1

        model = parse_model(model_raw)
        serial, serial_note, serial_problem = parse_serial(serial_raw)
        status = clean(status_raw)
        st = (status or "").lower()
        holder_name = clean(holder_raw)
        if holder_name and re.search(r"\s+buyout$", holder_name, re.IGNORECASE):
            holder_name = re.sub(r"\s+buyout$", "", holder_name, flags=re.IGNORECASE)
        self.source_counts["inventory TBR"] += st == "tbr"
        self.source_counts["inventory SALE"] += st == "sale"

        # The same device written on two sheets with identical details: keep one
        signature = (model.casefold() if model else None,
                     name_key(holder_name) if holder_name else None, st)
        for other in self.by_serial.get(serial, []) if serial else []:
            if self.inventory_sig.get(other) == signature:
                self.note(other, f"Also listed on Excel sheet '{sheet}' row {row} (same details)")
                self.rows["repeat of a device on another sheet, merged"] += 1
                return

        asset = self.new_asset(
            sheet, row, model=model or "Unknown device", serial_number=serial,
            category=guess_category(model, default=INVENTORY_SHEETS[sheet])
            if guess_category(model) != "Other" else INVENTORY_SHEETS[sheet],
            received_from=clean(from_raw), location=HOME_LOCATION,
        )
        self.rows["device created"] += 1
        for other in self.by_serial.get(serial, [])[:-1] if serial else []:
            if other in self.inventory_sig:
                self.flag(asset, f"Same serial number as '{other.source_sheet}' row {other.source_row}, "
                                 f"but different details", sheet, row)
                self.flag(other, f"Same serial number as '{sheet}' row {row}, but different details",
                          other.source_sheet, other.source_row)
        self.inventory_sig[asset] = signature
        if serial_note:
            self.note(asset, serial_note)
        if serial_problem:
            self.flag(asset, serial_problem, sheet, row)
        if problem := vague_model_problem(model):
            self.flag(asset, problem, sheet, row)

        holder = self.person(holder_name)
        if holder:
            asset.assignments.append(Assignment(person=holder, is_returned=(st == "returned")))

        price = price_to_cents(notes_raw) if st == "sale" else None
        if st == "tbr":
            asset.follow_ups.append(FollowUp(kind="return", person=holder, original_status=status))
            if not holder:
                self.flag(asset, "Marked TBR (to be returned) but nobody is named", sheet, row)
        elif st == "returned":
            asset.follow_ups.append(FollowUp(kind="return", person=holder, is_done=True,
                                             original_status=status))
        elif st == "sale":
            asset.lifecycle = "for_sale"
            if holder:
                asset.follow_ups.append(FollowUp(kind="buyout", person=holder, price_cents=price,
                                                 original_status=status))
        elif status:
            self.flag(asset, f"Unclear status '{status}'", sheet, row)
            self.note(asset, f"Excel status: {status}")

        note = clean(notes_raw)
        if note and price is None:
            self.note(asset, f"Excel note: {note}")

    # --- Returns & Buyouts: one row = one return or buyout ---

    def returns_row(self, sheet, row, cells):
        cells = list(cells) + [None] * 8
        model_raw, serial_raw, owner_raw, status_raw, acc_raw, price_raw, notes_raw, comm_raw = cells[:8]
        if all(clean(v) is None for v in cells[:8]):
            self.rows["empty, skipped"] += 1
            return

        model = parse_model(model_raw)
        serial, serial_note, serial_problem = parse_serial(serial_raw)
        owner = clean(owner_raw)
        status = clean(status_raw)
        st = (status or "").lower()
        accessories = clean(acc_raw)
        extra_notes = [n for n in (clean(notes_raw), clean(comm_raw)) if n]
        self.source_counts["open employee returns"] += st.startswith("to be returned")

        matches = self.by_serial.get(serial, []) if serial else []
        asset = matches[0] if matches else None

        def ensure_asset(**fields):
            nonlocal asset
            if asset is None:
                asset = self.new_asset(sheet, row, model=model or "Unknown device", serial_number=serial,
                                       category=guess_category(model), **fields)
                self.rows["device created"] += 1
                if serial_note:
                    self.note(asset, serial_note)
                if serial_problem:
                    self.flag(asset, serial_problem, sheet, row)
                if problem := vague_model_problem(model):
                    self.flag(asset, problem, sheet, row)
            if len(matches) > 1:
                self.flag(asset, "Serial number matches more than one device", sheet, row)
            return asset

        # Stock rows: the device sits in an inventory, nobody has it
        if owner and name_key(owner) in STOCK_OWNERS and not status:
            existed = asset is not None
            ensure_asset(received_from=owner)
            self.rows["stock row, matched to existing device" if existed else "stock row, new device"] += 1
            if not existed:
                self.rows["device created"] -= 1
            for text in ([f"Accessories: {accessories}"] if accessories else []) + extra_notes:
                self.note(asset, f"Excel note ({sheet} row {row}): {text}")
            return

        m = re.match(r"(to be returned|to be bought|returned|bought)\b[\s(]*(.*?)\)?$", st)
        existed = asset is not None
        ensure_asset()
        if existed:
            self.rows["follow-up added to existing device"] += 1
        person = self.person(owner)
        current = asset.current_assignment

        if not m:
            reason = f"Unclear status '{status}'" if status else "No status in Excel"
            self.flag(asset, reason, sheet, row)
            self.note(asset, f"Excel ({sheet} row {row}): owner '{owner or '-'}', status '{status or '-'}'"
                             + (f", accessories '{accessories}'" if accessories else ""))
            for text in extra_notes:
                self.note(asset, f"Excel note: {text}")
            return

        base, detail = m[1], status[len(m[1]):].strip(" ()") if status else ""
        kind = "return" if "return" in base else "buyout"
        done = base in ("returned", "bought")
        still_has_it = not (kind == "return" and done)   # buyers keep the device

        if still_has_it:
            if current is None and person:
                if existed and asset.source_sheet in INVENTORY_SHEETS:
                    self.flag(asset, f"Inventory sheet lists nobody, but '{sheet}' says {owner} has it",
                              sheet, row)
                asset.assignments.append(Assignment(person=person))
            elif current is not None and current.person is not person:
                self.flag(asset, f"Inventory says {current.person.name} has it, "
                                 f"'{sheet}' says {owner}", sheet, row)
        else:
            if current is not None and current.person is person:
                self.flag(asset, f"'{sheet}' says returned, but the inventory sheet still lists "
                                 f"{owner} as holder", sheet, row)
            elif person:
                asset.assignments.append(Assignment(person=person, is_returned=True))
        if kind == "buyout" and done:
            asset.lifecycle = "sold"

        same = [f for f in asset.follow_ups if f.kind == kind and f.person is person and f.is_done == done]
        if same:   # e.g. TBR on the Thinkpads sheet AND "to be returned" here: one task
            f = same[0]
            f.price_cents = f.price_cents or price_to_cents(price_raw)
            f.accessories = f.accessories or accessories
            f.original_status = f"{f.original_status} / {status}" if f.original_status else status
        else:
            asset.follow_ups.append(FollowUp(
                kind=kind, person=person, is_done=done, price_cents=price_to_cents(price_raw),
                accessories=accessories, original_status=status))
        if detail:
            self.note(asset, f"Excel status detail: {detail}")
        for text in extra_notes:
            self.note(asset, f"Excel note: {text}")


def similar_names(names):
    """Pairs that might be the same person spelled differently."""
    pairs = []
    names = sorted(names, key=str.casefold)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ka, kb = a.casefold(), b.casefold()
            ta, tb = ka.split(), kb.split()
            close = difflib.SequenceMatcher(None, ka, kb).ratio() >= 0.85
            # "Alex" vs "Alex Example", or "Sam Sample" vs "Samuel Sample"
            part = (len(ta) == 1 and ta[0] in tb) or (len(tb) == 1 and tb[0] in ta)
            nick = (len(ta) > 1 and len(tb) > 1 and ta[-1] == tb[-1]
                    and (ta[0].startswith(tb[0]) or tb[0].startswith(ta[0])))
            if close or part or nick:
                pairs.append((a, b))
    return pairs


def read_dashboard(wb):
    """The summary numbers from the Dashboard sheet: label row 4, values row 5."""
    if "Dashboard" not in wb.sheetnames:
        return {}
    ws = wb["Dashboard"]
    labels = [c.value for c in ws[4]]
    values = [c.value for c in ws[5]]
    return {clean(l): v for l, v in zip(labels, values) if clean(l)}


def run_import(path, session):
    wb = openpyxl.load_workbook(path, data_only=True)
    imp = Importer(session)
    for sheet in INVENTORY_SHEETS:
        for row, cells in enumerate(wb[sheet].iter_rows(min_row=2, values_only=True), start=2):
            imp.inventory_row(sheet, row, cells)
    for row, cells in enumerate(wb[RETURNS_SHEET].iter_rows(min_row=2, values_only=True), start=2):
        imp.returns_row(RETURNS_SHEET, row, cells)
    session.add_all(imp.people.values())
    session.commit()
    return imp, read_dashboard(wb)


def report(imp, dashboard, session):
    count = lambda q: session.scalar(select(func.count()).select_from(q.subquery()))
    open_f = lambda kind: count(select(FollowUp).where(FollowUp.kind == kind, FollowUp.is_done.is_(False)))
    lines = ["", "=== What happened to the Excel rows ==="]
    lines += [f"  {n:4}  {what}" for what, n in imp.rows.most_common()]

    lines += ["", "=== Cross-check with your Dashboard sheet ==="]
    checks = [("Devices in IT inventory", "inventory rows"),
              ("Awaiting return (inventory)", "inventory TBR"),
              ("Open employee returns", "open employee returns"),
              ("Marked for sale", "inventory SALE")]
    for label, key in checks:
        expected, got = dashboard.get(label), imp.source_counts[key]
        mark = "OK " if expected == got else "DIFF"
        lines.append(f"  [{mark}] {label}: Dashboard {expected}, rows read {got}")

    lines += ["", "=== In the app after import ===",
              f"  {count(select(Asset)):4}  devices",
              f"  {count(select(Person)):4}  people",
              f"  {count(select(Assignment).where(Assignment.is_returned.is_(False))):4}  devices currently with someone",
              f"  {open_f('return'):4}  open returns",
              f"  {open_f('buyout'):4}  open buyouts",
              f"  {count(select(Asset).where(Asset.lifecycle == 'for_sale')):4}  for sale",
              f"  {count(select(Asset).where(Asset.lifecycle == 'sold')):4}  sold",
              f"  {count(select(Asset).where(Asset.needs_review)):4}  flagged 'check data'"]

    lines += ["", f"=== Flagged rows ({len(imp.flags)}) ==="]
    by_reason = Counter(re.sub(r"\(.*\)|'.*'", "…", r) for _, _, r in imp.flags)
    lines += [f"  {n:4}  {r}" for r, n in by_reason.most_common()]
    lines += [f"     {s} row {r}: {why}" for s, r, why in sorted(imp.flags)]

    pairs = similar_names(p.name for p in imp.people.values())
    lines += ["", f"=== Names that might be the same person ({len(pairs)}) — kept separate ==="]
    lines += [f"     {a}  <->  {b}" for a, b in pairs]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path)
    parser.add_argument("--save", action="store_true", help="write to data/inventory.db")
    parser.add_argument("--replace", action="store_true", help="replace an existing data/inventory.db")
    args = parser.parse_args()

    if args.save and INVENTORY_DB.exists() and not args.replace:
        sys.exit(f"{INVENTORY_DB} already exists. Use --replace to back it up and replace it.")

    engine = make_engine("sqlite://")   # import in memory first; copy to disk only if all went well
    with Session(engine) as session:
        imp, dashboard = run_import(args.file, session)
        print(report(imp, dashboard, session))

    if not args.save:
        print("\nDry run: nothing was saved. Add --save to import for real.")
        return
    DATA_DIR.mkdir(exist_ok=True)
    if INVENTORY_DB.exists():
        print(f"\nBackup of the old database: {backup_database(INVENTORY_DB, 'before-import')}")
    tmp = INVENTORY_DB.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    raw, dst = engine.raw_connection(), sqlite3.connect(tmp)
    try:
        raw.driver_connection.backup(dst)
    finally:
        dst.close()
        raw.close()
    os.replace(tmp, INVENTORY_DB)   # all at once: never a half-written database
    print(f"\nSaved to {INVENTORY_DB}")


if __name__ == "__main__":
    main()
