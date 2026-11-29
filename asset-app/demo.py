"""Try the model with made-up data. Uses a temporary in-memory database."""
from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import Asset, Assignment, FollowUp, Note, Person, make_engine

engine = make_engine("sqlite://")  # nothing is written to disk

with Session(engine) as session:
    alex = Person(name="Alex Example")
    sam = Person(name="Sam Sample")
    laptop = Asset(category="laptop", model="Demo ThinkPad", serial_number="FAKE-001",
                   received_from="IT Office Inventory")
    # Same serial on purpose: stays a separate device, flagged for you to check
    other = Asset(category="laptop", model="Demo ThinkPad", serial_number="FAKE-001",
                  needs_review=True, review_reason="Serial number also used elsewhere")

    laptop.assignments.append(Assignment(person=alex, handed_out_on=date(2026, 1, 12),
                                         accessories="Charger"))
    laptop.follow_ups.append(FollowUp(kind="return", person=alex, due_on=date(2026, 12, 15)))
    laptop.notes.append(Note(text="Small scratch on the lid (demo note)"))

    session.add_all([alex, sam, laptop, other])
    session.commit()

    print("Assets with serial FAKE-001:")
    query = select(Asset).where(Asset.serial_number == "FAKE-001").order_by(Asset.id)
    for a in session.scalars(query):
        holder = a.current_holder.name if a.current_holder else "nobody"
        print(f"  #{a.id} {a.model} | holder: {holder} | review: {a.needs_review}")

    print("Open follow-ups:")
    for f in session.scalars(select(FollowUp).where(FollowUp.is_done.is_(False))):
        print(f"  {f.kind} for asset #{f.asset_id}, due {f.due_on}")

    print("Trying to give the same laptop to a second person...")
    session.add(Assignment(asset=laptop, person=sam, handed_out_on=date(2026, 2, 1)))
    try:
        session.commit()
        print("  Saved (this would be a bug)")
    except IntegrityError:
        session.rollback()  # undo the failed change
        print("  Blocked by the database, as intended")
