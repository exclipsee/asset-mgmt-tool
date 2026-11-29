"""The data model: each class is a table, each object is a row."""
from datetime import date, datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, create_engine, event, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

LIFECYCLES = ("active", "for_sale", "sold", "retired")
FOLLOW_UP_KINDS = ("return", "buyout")


class Base(DeclarativeBase):
    """All table classes inherit from this, so SQLAlchemy can find them."""


def one_of(column, *values):
    """A rule the database enforces: the column accepts only these values."""
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=f"valid_{column}")


class Person(Base):
    __tablename__ = "people"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]  # not unique: two people can share a name


class Asset(Base):
    __tablename__ = "assets"
    __table_args__ = (one_of("lifecycle", *LIFECYCLES),)

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str]                      # Laptop, iPhone, Android, MacBook...
    model: Mapped[str]
    # "str | None" means optional. Indexed for fast search, deliberately NOT unique.
    serial_number: Mapped[str | None] = mapped_column(index=True)
    lifecycle: Mapped[str] = mapped_column(default="active")
    received_from: Mapped[str | None]          # person or place the device came from
    location: Mapped[str | None]
    warranty_end: Mapped[date | None]

    # Manual review flag, for example for a doubtful serial number
    needs_review: Mapped[bool] = mapped_column(default=False)
    review_reason: Mapped[str | None]

    # Where an imported record came from, so you can compare it with Excel
    source_sheet: Mapped[str | None]
    source_row: Mapped[int | None]

    # Shortcuts for Python. These do not create extra columns.
    assignments: Mapped[list["Assignment"]] = relationship(
        back_populates="asset", order_by="Assignment.id")
    follow_ups: Mapped[list["FollowUp"]] = relationship(
        back_populates="asset", order_by="FollowUp.id")
    notes: Mapped[list["Note"]] = relationship(back_populates="asset", order_by="Note.id")

    @property
    def current_assignment(self):
        """Worked out from the assignments instead of being stored a second time."""
        for a in self.assignments:
            if not a.is_returned:
                return a
        return None

    @property
    def current_holder(self):
        a = self.current_assignment
        return a.person if a else None

    @property
    def open_follow_ups(self):
        return [f for f in self.follow_ups if not f.is_done]


class Assignment(Base):
    """Who has or had a device. is_returned False = still has it."""
    __tablename__ = "assignments"
    __table_args__ = (
        # At most ONE open assignment per asset
        Index("one_open_assignment_per_asset", "asset_id", unique=True,
              sqlite_where=text("is_returned = 0")),
        CheckConstraint("returned_on >= handed_out_on", name="return_after_handout"),
        CheckConstraint("returned_on IS NULL OR is_returned = 1", name="return_date_means_returned"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"))
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    handed_out_on: Mapped[date | None]         # None = date unknown (old data)
    # Separate from the date: old "Returned" rows are back, date unknown
    is_returned: Mapped[bool] = mapped_column(default=False)
    returned_on: Mapped[date | None]
    accessories: Mapped[str | None]

    asset: Mapped[Asset] = relationship(back_populates="assignments")
    person: Mapped[Person] = relationship()


class FollowUp(Base):
    """Something to do, or that was done: a return or an employee buyout."""
    __tablename__ = "follow_ups"
    __table_args__ = (one_of("kind", *FOLLOW_UP_KINDS),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    kind: Mapped[str]
    due_on: Mapped[date | None]
    completed_on: Mapped[date | None]
    # Separate from the date: old "Returned"/"Bought" rows are done, date unknown
    is_done: Mapped[bool] = mapped_column(default=False)
    price_cents: Mapped[int | None]            # what the employee pays; 19999 = 199.99 EUR
    accessories: Mapped[str | None]
    original_status: Mapped[str | None]        # the untouched Excel text

    asset: Mapped[Asset] = relationship(back_populates="follow_ups")
    person: Mapped[Person | None] = relationship()


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"))
    text: Mapped[str]
    # When the note was saved in the app (UTC), not when an old Excel note was written
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    asset: Mapped[Asset] = relationship(back_populates="notes")


def make_engine(url):
    """Connect to the database and create any missing tables."""
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        # SQLite does not check links between tables unless this is switched on
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    return engine
