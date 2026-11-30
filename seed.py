"""Fill demo.db with made-up data. Running it again starts over.

See the demo in the browser:  ASSET_DB=demo.db python app.py
"""
from datetime import date
from pathlib import Path

from sqlalchemy.orm import Session

from models import Asset, Assignment, Base, FollowUp, Note, Person, make_engine

DEMO_DB = Path(__file__).with_name("demo.db")
assert DEMO_DB.name == "demo.db", "Safety check: only ever reset the demo database"
engine = make_engine(f"sqlite:///{DEMO_DB}")
Base.metadata.drop_all(engine)
Base.metadata.create_all(engine)

alex, sam, kim = Person(name="Alex Example"), Person(name="Sam Sample"), Person(name="Kim Muster")


def asset(category, model, serial=None, **extra):
    return Asset(category=category, model=model, serial_number=serial,
                 received_from="IT Office Inventory", **extra)


a1 = asset("Thinkpad", "ThinkPad T14s Gen 3", "FAKE-001", location="MUC")
a1.assignments.append(Assignment(person=alex, handed_out_on=date(2026, 1, 12), accessories="Charger"))
a1.follow_ups.append(FollowUp(kind="return", person=alex, due_on=date(2026, 11, 15)))
a1.notes.append(Note(text="Small scratch on the lid (demo note)"))

a2 = asset("Thinkpad", "ThinkPad X1 Yoga Gen 7", "FAKE-001", location="MUC",
           needs_review=True, review_reason="Serial number also used elsewhere")

a3 = asset("iPhone", "iPhone 15", "FAKE-002", lifecycle="for_sale")
a3.assignments.append(Assignment(person=sam, handed_out_on=None))
a3.follow_ups.append(FollowUp(kind="buyout", person=sam, price_cents=20000))

a4 = asset("MacBook", "MacBook Pro M3", "FAKE-003", location="MUC", lifecycle="for_sale")

a5 = asset("Android", "Samsung S23", location="MUC")
a5.assignments.append(Assignment(person=kim, handed_out_on=date(2026, 3, 2),
                                 is_returned=True, returned_on=date(2026, 9, 30)))
a5.follow_ups.append(FollowUp(kind="return", person=kim, is_done=True, completed_on=date(2026, 9, 30)))

with Session(engine) as session:
    session.add_all([a1, a2, a3, a4, a5])
    session.commit()
print("demo.db filled with 5 made-up devices.")
