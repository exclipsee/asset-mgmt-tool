"""The web app. Each route connects one URL to one Python function."""
import hashlib
import io
import os
import re
import secrets
import time
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from flask import (Flask, abort, flash, redirect, render_template, request, send_file,
                   session as cookie, url_for)
from collections import Counter

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload
from werkzeug.security import check_password_hash, generate_password_hash

from import_excel import similar_names

from models import FOLLOW_UP_KINDS, LIFECYCLES, Asset, Assignment, FollowUp, Note, Person, make_engine
from storage import DATA_DIR, INVENTORY_DB, backup_database

# The real database by default; ASSET_DB=demo.db runs the app on the made-up data
DATABASE = Path(os.environ.get("ASSET_DB", INVENTORY_DB)).resolve()
IS_DEMO = DATABASE.name == "demo.db"
PORT = int(os.environ.get("ASSET_PORT", 5050))  # not 5000: macOS AirPlay uses that

DATA_DIR.mkdir(exist_ok=True)
SECRET_FILE = DATA_DIR / "secret_key"
if not SECRET_FILE.exists():
    SECRET_FILE.write_text(secrets.token_hex(32))
    SECRET_FILE.chmod(0o600)

LOCAL_HOSTS = ["127.0.0.1", "localhost"]
# This Mac's private Tailscale address, e.g. my-mac.tail1234.ts.net (set by inventory.sh)
REMOTE_HOSTS = [h.strip() for h in os.environ.get("ASSET_REMOTE_HOSTS", "").split(",") if h.strip()]
PASSWORD_FILE = DATA_DIR / "remote_password"   # a hash, never the password itself

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_FILE.read_text().strip(),
    # Only answer requests addressed to this computer or its Tailscale address
    TRUSTED_HOSTS=LOCAL_HOSTS + REMOTE_HOSTS,
    SESSION_COOKIE_SAMESITE="Strict",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    TEMPLATES_AUTO_RELOAD=True,  # edited pages show up without a restart
)

# Sort choices for the lists: address-bar value -> label in the "Sort" menu.
# Rows have no "added on" date, but ids count up as rows are added, so id order = date added.
DEVICE_SORTS = {"": "Type", "newest": "Newest added", "oldest": "Oldest added",
                "model": "Model A–Z", "model_desc": "Model Z–A", "holder": "Holder A–Z"}
PEOPLE_SORTS = {"": "Name A–Z", "name_desc": "Name Z–A",
                "newest": "Newest added", "oldest": "Oldest added"}
engine = make_engine(f"sqlite:///{DATABASE}")


# ---------- remote access: password required for everything not typed on this Mac ----------

def is_remote():
    # Tailscale Serve forwards requests and adds X-Forwarded-For; a browser on this Mac never does
    return "X-Forwarded-For" in request.headers or request.host.split(":")[0] not in LOCAL_HOSTS


def password_hash():
    return PASSWORD_FILE.read_text().strip() if PASSWORD_FILE.exists() else None


def login_stamp(stored_hash):
    """Changes whenever the password changes, which logs out every other device."""
    return hashlib.sha256(stored_hash.encode()).hexdigest()[:16]


@app.before_request
def require_login_when_remote():
    if not is_remote() or request.endpoint in ("login", "static"):
        return None
    stored = password_hash()
    if stored is None or cookie.get("remote_login") != login_stamp(stored):
        return redirect(url_for("login", next=request.full_path))
    return None


FAILED_LOGINS = []   # times of recent wrong passwords


@app.route("/login", methods=["GET", "POST"])
def login():
    if not is_remote():
        return redirect(url_for("asset_list"))
    stored = password_hash()
    target = request.values.get("next", "")
    # Only pages of this app: "//other.site" or "/\other.site" would leave it
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        target = url_for("dashboard")
    if request.method == "POST" and stored:
        now = time.time()
        FAILED_LOGINS[:] = [t for t in FAILED_LOGINS if now - t < 300]
        if len(FAILED_LOGINS) >= 5:
            flash("Too many wrong passwords. Wait 5 minutes and try again.", "warn")
        elif check_password_hash(stored, request.form.get("password", "")):
            cookie.clear()
            cookie.permanent = True   # stay logged in for 30 days on this device
            cookie["remote_login"] = login_stamp(stored)
            return redirect(target)
        else:
            FAILED_LOGINS.append(now)
            time.sleep(1)
            flash("Wrong password.", "warn")
    return render_template("login.html", password_set=stored is not None, next=target)


@app.post("/logout")
def logout():
    cookie.clear()
    return redirect(url_for("login"))


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if is_remote():
        abort(403, "Remote access settings can only be changed on the Mac that runs the app.")
    if request.method == "POST":
        if request.form.get("action") == "disable":
            PASSWORD_FILE.unlink(missing_ok=True)
            flash("Remote access is off. Other devices can no longer log in.", "ok")
        else:
            new, again = request.form.get("password", ""), request.form.get("password_again", "")
            if len(new) < 10:
                flash("Please use at least 10 characters.", "warn")
            elif new != again:
                flash("The two passwords are different.", "warn")
            else:
                PASSWORD_FILE.write_text(generate_password_hash(new))
                PASSWORD_FILE.chmod(0o600)
                flash("Password saved. Other devices were logged out and need the new password.", "ok")
        return redirect(url_for("settings"))
    return render_template("settings.html", password_set=password_hash() is not None,
                           remote_urls=[f"https://{h}" for h in REMOTE_HOSTS])


# ---------- protection against other websites sending forms to this app ----------

@app.before_request
def check_form_token():
    if request.method == "POST":
        expected = cookie.get("csrf")
        if not expected or not secrets.compare_digest(expected, request.form.get("csrf", "")):
            abort(400, "The form expired. Go back, reload the page and try again.")


@app.context_processor
def page_globals():
    if "csrf" not in cookie:
        cookie["csrf"] = secrets.token_hex(16)
    return {"csrf_token": cookie["csrf"], "is_demo": IS_DEMO, "today": date.today(),
            "is_remote": is_remote(),
            "LIFECYCLES": LIFECYCLES, "FOLLOW_UP_KINDS": FOLLOW_UP_KINDS}


@app.template_filter("d")
def format_date(value, unknown="date unknown"):
    return value.strftime("%d.%m.%Y") if value else unknown


@app.template_filter("eur")
def format_eur(cents):
    return f"{cents / 100:,.2f} €".replace(",", " ") if cents is not None else ""


# ---------- reading form fields ----------

class FormError(ValueError):
    pass


def text_field(name, required=False, label=None):
    value = re.sub(r"\s+", " ", request.form.get(name, "")).strip() or None
    if required and not value:
        raise FormError(f"Please fill in: {label or name}")
    return value


def date_field(name, label):
    value = text_field(name)
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise FormError(f"{label}: not a valid date")


def price_field(name):
    value = text_field(name)
    if not value:
        return None
    try:
        euros = Decimal(value.replace("€", "").replace(" ", "").replace(",", "."))
    except InvalidOperation:
        raise FormError("Price: please enter a number like 199.99")
    if euros < 0:
        raise FormError("Price cannot be negative")
    return int(euros * 100)


def find_or_create_person(session, name):
    """Same name (ignoring upper/lower case) = same person."""
    if not name:
        return None
    for person in session.scalars(select(Person).order_by(Person.id)):
        if person.name.casefold() == name.casefold():
            return person
    person = Person(name=name)
    session.add(person)
    return person


def all_people(session):
    return session.scalars(select(Person.name).distinct().order_by(Person.name)).all()


def all_categories(session):
    return session.scalars(select(Asset.category).distinct().order_by(Asset.category)).all()


def get_asset(session, asset_id):
    asset = session.get(Asset, asset_id)
    if asset is None:
        abort(404)
    return asset


def back_to(asset):
    """After a device form: go back to the device, or to the person's page the form came from."""
    back = request.form.get("back", "")
    if re.fullmatch(r"/people/\d+", back):
        return redirect(back)
    return redirect(url_for("asset_detail", asset_id=asset.id))


WITH_DETAILS = (selectinload(Asset.assignments).selectinload(Assignment.person),
                selectinload(Asset.follow_ups).selectinload(FollowUp.person))
IN_INVENTORY = ("active", "for_sale")   # sold and retired devices are history


# ---------- dashboard ----------

def bar_rows(counts, link):
    """Counter items -> rows for a bar chart, longest bar = 100%."""
    top = max((n for _, n in counts), default=1)
    return [{"label": label, "value": n, "pct": round(n / top * 100, 1), "url": link(label)}
            for label, n in counts]


@app.route("/")
def dashboard():
    today = date.today()
    with Session(engine) as session:
        assets = session.scalars(select(Asset).options(*WITH_DETAILS)).all()
        in_inventory = [a for a in assets if a.lifecycle in IN_INVENTORY]
        open_tasks = [f for a in assets for f in a.open_follow_ups]
        returns = [f for f in open_tasks if f.kind == "return"]
        stats = {
            "inventory": len(in_inventory),
            "with_people": sum(1 for a in in_inventory if a.current_holder),
            "in_stock": sum(1 for a in assets if a.lifecycle == "active" and not a.current_holder),
            "open_returns": len(returns),
            "overdue": sum(1 for f in returns if f.due_on and f.due_on < today),
            "open_buyouts": sum(1 for f in open_tasks if f.kind == "buyout"),
            "for_sale": sum(1 for a in assets if a.lifecycle == "for_sale"),
            "check": sum(1 for a in assets if a.needs_review),
        }
        by_category = bar_rows(Counter(a.category for a in in_inventory).most_common(),
                               lambda c: url_for("asset_list", category=c))
        returns_by_category = bar_rows(Counter(f.asset.category for f in returns).most_common(),
                                       lambda c: url_for("follow_up_list", kind="return", q=c))
        people = Counter(f.person for f in returns if f.person).most_common(8)
        top_people = bar_rows([(p.name, n) for p, n in people], lambda _: "")
        for row, (p, _) in zip(top_people, people):
            row["url"] = url_for("person_detail", person_id=p.id)
        due_soon = sorted((f for f in returns if f.due_on), key=lambda f: f.due_on)[:6]
        return render_template("dashboard.html", stats=stats, by_category=by_category,
                               returns_by_category=returns_by_category, top_people=top_people,
                               due_soon=due_soon)


# ---------- device list ----------

@app.route("/devices")
def asset_list():
    # Values from the address bar, for example /devices?q=think&category=Thinkpad
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    attention = request.args.get("attention") == "1"
    lifecycle = request.args.get("lifecycle", "")
    holder = request.args.get("holder", "")   # "none" = in stock, "yes" = with someone
    sort = request.args.get("sort", "")
    if sort not in DEVICE_SORTS:
        sort = ""

    with Session(engine) as session:
        query = select(Asset).options(*WITH_DETAILS).order_by(Asset.category, Asset.model, Asset.id)
        if category:
            query = query.where(Asset.category == category)
        if lifecycle in LIFECYCLES:
            query = query.where(Asset.lifecycle == lifecycle)
        if q:
            # Match the model, the serial number OR the current holder's name
            held_by_match = Asset.assignments.any(
                Assignment.is_returned.is_(False)
                & Assignment.person.has(Person.name.icontains(q, autoescape=True))
            )
            query = query.where(or_(
                Asset.model.icontains(q, autoescape=True),
                Asset.serial_number.icontains(q.replace(" ", ""), autoescape=True),
                held_by_match,
            ))

        assets = list(session.scalars(query))
        if attention:
            assets = [a for a in assets if a.needs_review]
        if holder == "none":
            assets = [a for a in assets if a.lifecycle == "active" and not a.current_holder]
        elif holder == "yes":
            assets = [a for a in assets if a.lifecycle in IN_INVENTORY and a.current_holder]

        def model_key(a):
            return ((a.model or "").casefold(), a.id)
        if sort == "newest":
            assets.sort(key=lambda a: a.id, reverse=True)
        elif sort == "oldest":
            assets.sort(key=lambda a: a.id)
        elif sort == "model":
            assets.sort(key=model_key)
        elif sort == "model_desc":
            assets.sort(key=model_key, reverse=True)
        elif sort == "holder":
            # Devices nobody has go last
            assets.sort(key=lambda a: (a.current_holder is None,
                                       a.current_holder.name.casefold() if a.current_holder else "",
                                       *model_key(a)))

        # Render while the session is open, so related records can still be loaded
        return render_template(
            "list.html", assets=assets, categories=all_categories(session), q=q,
            category=category, attention=attention, lifecycle=lifecycle, holder=holder,
            sort=sort, sorts=DEVICE_SORTS,
        )


@app.post("/devices/bulk")
def bulk_action():
    back = request.form.get("back", "")
    if not back.startswith("/devices"):
        back = url_for("asset_list")
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
    action = request.form.get("action", "")
    with Session(engine) as session:
        assets = session.scalars(select(Asset).where(Asset.id.in_(ids)).options(*WITH_DETAILS)).all()
        if not assets:
            flash("No devices were selected.", "warn")
            return redirect(back)
        n = len(assets)
        if action.startswith("status:") and action[7:] in LIFECYCLES:
            for a in assets:
                a.lifecycle = action[7:]
            message = f"Status set to “{action[7:].replace('_', ' ')}” for {n} devices."
        elif action == "location":
            try:
                location = text_field("location", required=True, label="New location")
            except FormError as e:
                flash(str(e), "warn")
                return redirect(back)
            for a in assets:
                a.location = location
            message = f"Location set to “{location}” for {n} devices."
        elif action == "return":
            done, skipped = 0, 0
            for a in assets:
                current = a.current_assignment
                if current is None or a.lifecycle == "sold":
                    skipped += 1
                    continue
                current.is_returned, current.returned_on = True, max(date.today(), current.handed_out_on or date.min)
                for f in a.open_follow_ups:
                    if f.kind == "return" and f.person in (current.person, None):
                        f.is_done, f.completed_on = True, current.returned_on
                done += 1
            message = f"Return recorded for {done} devices" + (
                f"; {skipped} skipped because nobody had them or they were sold." if skipped else ".")
        elif action == "checked":
            flagged = [a for a in assets if a.needs_review]
            for a in flagged:
                a.notes.append(Note(text=f"Checked: {a.review_reason or 'flag cleared'}"))
                a.needs_review, a.review_reason = False, None
            message = f"{len(flagged)} devices marked as checked."
        else:
            flash("Choose what to do with the selected devices.", "warn")
            return redirect(back)
        session.commit()
        flash(message, "ok")
        return redirect(back)


# ---------- people ----------

@app.route("/people")
def people_list():
    q = request.args.get("q", "").strip()
    with Session(engine) as session:
        people = sorted(session.scalars(select(Person)).all(), key=lambda p: p.name.casefold())
        assignments = session.scalars(select(Assignment).options(selectinload(Assignment.asset))).all()
        tasks = session.scalars(select(FollowUp).where(FollowUp.is_done.is_(False))).all()
        has_now = Counter(a.person_id for a in assignments
                          if not a.is_returned and a.asset.lifecycle != "sold")
        ever = Counter(a.person_id for a in assignments)
        open_tasks = Counter(f.person_id for f in tasks)

        by_name = {}
        for p in people:
            by_name.setdefault(p.name, p)
        duplicates = [(by_name[a], by_name[b]) for a, b in similar_names(by_name)]

        if q:
            people = [p for p in people if q.casefold() in p.name.casefold()]
        sort = request.args.get("sort", "")
        if sort not in PEOPLE_SORTS:
            sort = ""
        if sort == "name_desc":
            people.reverse()
        elif sort == "newest":
            people.sort(key=lambda p: p.id, reverse=True)
        elif sort == "oldest":
            people.sort(key=lambda p: p.id)
        return render_template("people.html", people=people, has_now=has_now, ever=ever,
                               open_tasks=open_tasks, duplicates=duplicates, q=q,
                               sort=sort, sorts=PEOPLE_SORTS)


def get_person(session, person_id):
    person = session.get(Person, person_id)
    if person is None:
        abort(404)
    return person


@app.route("/people/<int:person_id>")
def person_detail(person_id):
    with Session(engine) as session:
        person = get_person(session, person_id)
        assignments = session.scalars(select(Assignment).where(Assignment.person_id == person.id)
                                      .options(selectinload(Assignment.asset)).order_by(Assignment.id)).all()
        tasks = session.scalars(select(FollowUp).where(FollowUp.person_id == person.id)
                                .options(selectinload(FollowUp.asset)).order_by(FollowUp.id)).all()
        others = sorted(session.scalars(select(Person).where(Person.id != person.id)).all(),
                        key=lambda p: p.name.casefold())
        # Devices that can be handed out: in use (not for sale/sold/retired) and nobody has them
        in_stock = [a for a in session.scalars(select(Asset).where(Asset.lifecycle == "active")
                                               .options(selectinload(Asset.assignments)))
                    if not a.current_assignment]
        in_stock.sort(key=lambda a: (a.category.casefold(), (a.model or "").casefold(), a.id))
        return render_template(
            "person.html", person=person,
            current=[a for a in assignments if not a.is_returned],
            past=[a for a in assignments if a.is_returned],
            open_tasks=[f for f in tasks if not f.is_done],
            done_tasks=[f for f in tasks if f.is_done], others=others, in_stock=in_stock)


@app.post("/people/<int:person_id>/rename")
def person_rename(person_id):
    with Session(engine) as session:
        person = get_person(session, person_id)
        try:
            person.name = text_field("name", required=True, label="Name")
        except FormError as e:
            flash(str(e), "warn")
        else:
            session.commit()
            flash("Name saved.", "ok")
        return redirect(url_for("person_detail", person_id=person_id))


@app.post("/people/merge")
def people_merge():
    """Move everything from one person to another, then remove the first one."""
    try:
        keep_id, drop_id = int(request.form["keep"]), int(request.form["drop"])
    except (KeyError, ValueError):
        abort(400)
    if keep_id == drop_id:
        flash("Choose two different people.", "warn")
        return redirect(url_for("person_detail", person_id=keep_id))
    with Session(engine) as session:
        keep, drop = get_person(session, keep_id), get_person(session, drop_id)
        moved = 0
        for model in (Assignment, FollowUp):
            for row in session.scalars(select(model).where(model.person_id == drop.id)):
                row.person = keep
                moved += 1
        dropped_name = drop.name
        session.delete(drop)
        session.commit()
        flash(f"Merged “{dropped_name}” into “{keep.name}” ({moved} records moved).", "ok")
        return redirect(url_for("person_detail", person_id=keep.id))


# ---------- open follow-ups ----------

@app.route("/follow-ups")
def follow_up_list():
    kind = request.args.get("kind", "")
    q = request.args.get("q", "").strip()
    overdue = request.args.get("overdue") == "1"
    with Session(engine) as session:
        query = select(FollowUp).where(FollowUp.is_done.is_(False)).options(
            selectinload(FollowUp.person), selectinload(FollowUp.asset))
        if overdue:
            query = query.where(FollowUp.due_on < date.today())
        if kind in FOLLOW_UP_KINDS:
            query = query.where(FollowUp.kind == kind)
        if q:
            query = query.where(or_(
                FollowUp.person.has(Person.name.icontains(q, autoescape=True)),
                FollowUp.asset.has(Asset.model.icontains(q, autoescape=True)),
                FollowUp.asset.has(Asset.serial_number.icontains(q, autoescape=True)),
                FollowUp.asset.has(Asset.category == q),
            ))
        items = session.scalars(query).all()
        # Overdue first, then by due date, then the ones without a date
        items.sort(key=lambda f: (f.due_on is None, f.due_on or date.max,
                                  f.person.name.casefold() if f.person else ""))
        return render_template("follow_ups.html", items=items, kind=kind, q=q, overdue=overdue)


# ---------- one device ----------

@app.route("/assets/<int:asset_id>")
def asset_detail(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        return render_template("detail.html", asset=asset, timeline=build_timeline(asset),
                               people=all_people(session))


def build_timeline(asset):
    """Merge handouts, returns, follow-ups and notes into one list, newest first."""
    events = []
    for a in asset.assignments:
        events.append((a.handed_out_on, f"Handed out to {a.person.name}"
                       + (f" (with {a.accessories})" if a.accessories else "")))
        if a.is_returned:
            events.append((a.returned_on, f"Returned by {a.person.name}"))
    for f in asset.follow_ups:
        who = f" – {f.person.name}" if f.person else ""
        if f.is_done:
            events.append((f.completed_on, f"{f.kind.capitalize()} completed{who}"))
    for n in asset.notes:
        events.append((n.created_at.date(), f"Note: {n.text}"))
    # Entries without a date go to the bottom
    return sorted(events, key=lambda e: (e[0] is not None, str(e[0])), reverse=True)


ASSET_FIELDS = ("category", "model", "serial_number", "lifecycle", "received_from",
                "location", "warranty_end", "needs_review", "review_reason")


def read_asset_form():
    values = {
        "category": text_field("category", required=True, label="Category"),
        "model": text_field("model", required=True, label="Model"),
        "serial_number": (text_field("serial_number") or "").replace(" ", "").upper() or None,
        "lifecycle": request.form.get("lifecycle", "active"),
        "received_from": text_field("received_from"),
        "location": text_field("location"),
        "warranty_end": date_field("warranty_end", "Warranty ends"),
        "needs_review": request.form.get("needs_review") == "on",
        "review_reason": text_field("review_reason"),
    }
    if values["lifecycle"] not in LIFECYCLES:
        raise FormError("Unknown status")
    if not values["needs_review"]:
        values["review_reason"] = None
    return values


def warn_if_serial_used(session, asset):
    if not asset.serial_number:
        return
    others = session.scalars(select(Asset).where(
        Asset.serial_number == asset.serial_number, Asset.id != asset.id)).all()
    if others:
        flash(f"Note: serial number {asset.serial_number} is also used by device "
              + ", ".join(f"#{o.id}" for o in others) + ". Saved anyway.", "warn")


@app.route("/assets/new", methods=["GET", "POST"])
def asset_new():
    with Session(engine) as session:
        form = {}
        if request.method == "POST":
            form = request.form
            try:
                asset = Asset(**read_asset_form())
            except FormError as e:
                flash(str(e), "warn")
            else:
                session.add(asset)
                session.commit()
                warn_if_serial_used(session, asset)
                flash("Device added.", "ok")
                return back_to(asset)
        return render_template("asset_form.html", asset=None, form=form,
                               categories=all_categories(session))


@app.route("/assets/<int:asset_id>/edit", methods=["GET", "POST"])
def asset_edit(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        form = {f: getattr(asset, f) for f in ASSET_FIELDS}
        form["warranty_end"] = asset.warranty_end.isoformat() if asset.warranty_end else None
        if request.method == "POST":
            form = request.form
            try:
                values = read_asset_form()
            except FormError as e:
                flash(str(e), "warn")
            else:
                for field, value in values.items():
                    setattr(asset, field, value)
                session.commit()
                warn_if_serial_used(session, asset)
                flash("Changes saved.", "ok")
                return back_to(asset)
        return render_template("asset_form.html", asset=asset, form=form,
                               categories=all_categories(session))


def handout_fields():
    """The fields of every "hand out" form: date, return due date, accessories."""
    return (date_field("handed_out_on", "Date") or date.today(),
            date_field("return_due", "Return due"), text_field("accessories"))


def give_device(asset, person, handed_out_on, due, accessories):
    """Hand a device that nobody has to a person."""
    asset.assignments.append(Assignment(person=person, handed_out_on=handed_out_on,
                                        accessories=accessories))
    if due:
        asset.follow_ups.append(FollowUp(kind="return", person=person, due_on=due,
                                         accessories=accessories))
    if asset.lifecycle != "active":
        asset.lifecycle = "active"


def take_back(asset, returned_on, close_tasks=True):
    """Record that the current holder gave the device back. Returns how many return tasks closed."""
    current = asset.current_assignment
    if current.handed_out_on and returned_on < current.handed_out_on:
        raise FormError("The return date is before the handout date.")
    current.is_returned, current.returned_on = True, returned_on
    closed = 0
    if close_tasks:
        for f in asset.open_follow_ups:
            if f.kind == "return" and f.person in (current.person, None):
                f.is_done, f.completed_on = True, returned_on
                closed += 1
    return closed


@app.post("/assets/<int:asset_id>/hand-out")
def hand_out(asset_id):
    """Give a device to a person. With reassign=1 the current holder gives it back on the same day."""
    reassign = request.form.get("reassign") == "1"
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        previous = asset.current_holder
        try:
            if previous and not reassign:
                raise FormError(f"{previous.name} still has this device. Record the return first.")
            name = text_field("person", required=True, label="Person")
            handed_out_on, due, accessories = handout_fields()
            if previous and previous.name.casefold() == name.casefold():
                raise FormError(f"{previous.name} already has this device.")
            if previous:
                take_back(asset, handed_out_on)
        except FormError as e:
            flash(str(e), "warn")
            return back_to(asset)
        person = find_or_create_person(session, name)
        give_device(asset, person, handed_out_on, due, accessories)
        session.commit()
        flash(f"Moved from {previous.name} to {person.name}." if previous
              else f"Handed out to {person.name}.", "ok")
        return back_to(asset)


@app.post("/assets/<int:asset_id>/return")
def record_return(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        current = asset.current_assignment
        try:
            if current is None:
                raise FormError("Nobody has this device at the moment.")
            returned_on = date_field("returned_on", "Date") or date.today()
            closed = take_back(asset, returned_on, request.form.get("close_tasks") == "on")
        except FormError as e:
            flash(str(e), "warn")
            return back_to(asset)
        if note := text_field("note"):
            asset.notes.append(Note(text=note))
        session.commit()
        flash(f"{asset.model} returned to stock from {current.person.name}"
              + (f", {closed} return task closed." if closed else "."), "ok")
        return back_to(asset)


@app.post("/people/<int:person_id>/give")
def person_give(person_id):
    """From a person's page: hand them a device that is in stock."""
    with Session(engine) as session:
        person = get_person(session, person_id)
        back = redirect(url_for("person_detail", person_id=person.id))
        asset_id = request.form.get("asset_id", "")
        asset = session.get(Asset, int(asset_id)) if asset_id.isdigit() else None
        try:
            if asset is None:
                raise FormError("Choose a device.")
            if asset.current_holder:
                raise FormError(f"{asset.current_holder.name} has this device now. Choose another one.")
            handed_out_on, due, accessories = handout_fields()
        except FormError as e:
            flash(str(e), "warn")
            return back
        give_device(asset, person, handed_out_on, due, accessories)
        session.commit()
        flash(f"{asset.model} handed out to {person.name}.", "ok")
        return back


@app.post("/assets/<int:asset_id>/follow-ups")
def follow_up_add(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        try:
            kind = request.form.get("kind")
            if kind not in FOLLOW_UP_KINDS:
                raise FormError("Choose return or buyout")
            name = text_field("person") or (asset.current_holder.name if asset.current_holder else None)
            follow_up = FollowUp(kind=kind, due_on=date_field("due_on", "Due"),
                                 price_cents=price_field("price"), accessories=text_field("accessories"),
                                 person=find_or_create_person(session, name))
        except FormError as e:
            flash(str(e), "warn")
            return back_to(asset)
        asset.follow_ups.append(follow_up)
        if kind == "buyout" and asset.lifecycle == "active":
            asset.lifecycle = "for_sale"
        session.commit()
        flash(f"{kind.capitalize()} task added.", "ok")
        return back_to(asset)


@app.post("/follow-ups/<int:follow_up_id>/done")
def follow_up_done(follow_up_id):
    with Session(engine) as session:
        f = session.get(FollowUp, follow_up_id)
        if f is None:
            abort(404)
        asset = f.asset
        f.is_done, f.completed_on = True, date.today()
        current = asset.current_assignment
        if f.kind == "return" and current and f.person in (current.person, None):
            # Returned = the device is back with you
            current.is_returned, current.returned_on = True, date.today()
            if current.handed_out_on and current.returned_on < current.handed_out_on:
                current.returned_on = current.handed_out_on
        if f.kind == "buyout":
            asset.lifecycle = "sold"    # the buyer keeps the device
        session.commit()
        flash(f"{f.kind.capitalize()} marked as done"
              + (" and the device is marked sold." if f.kind == "buyout" else "."), "ok")
        if request.form.get("next") == "follow-ups":
            return redirect(url_for("follow_up_list"))
        return back_to(asset)


@app.post("/assets/<int:asset_id>/notes")
def note_add(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        text = text_field("text")
        if text:
            asset.notes.append(Note(text=text))
            session.commit()
            flash("Note added.", "ok")
        return back_to(asset)


@app.post("/assets/<int:asset_id>/reviewed")
def mark_reviewed(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        if asset.needs_review:
            asset.notes.append(Note(text=f"Checked: {asset.review_reason or 'flag cleared'}"))
            asset.needs_review, asset.review_reason = False, None
            session.commit()
            flash("Marked as checked. The old reason was kept as a note.", "ok")
        return back_to(asset)


# ---------- Excel export ----------

@app.route("/export.xlsx")
def export_xlsx():
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    def sheet(wb, title, header, rows):
        ws = wb.create_sheet(title)
        ws.append(header)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in rows:
            ws.append(row)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for i, col in enumerate(ws.columns, start=1):
            width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
            ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 8), 60)
            for c in col:
                if isinstance(c.value, date):
                    c.number_format = "DD.MM.YYYY"

    eur = lambda cents: cents / 100 if cents is not None else None
    name = lambda p: p.name if p else None
    with Session(engine) as session:
        assets = session.scalars(select(Asset).order_by(Asset.category, Asset.model, Asset.id)).all()
        wb = Workbook()
        wb.remove(wb.active)
        sheet(wb, "Devices",
              ["ID", "Category", "Model", "Serial Number", "Status", "Currently with", "Received from",
               "Location", "Warranty ends", "Open tasks", "Check data", "Why", "Excel sheet", "Excel row"],
              [[a.id, a.category, a.model, a.serial_number, a.lifecycle.replace("_", " "),
                name(a.current_holder), a.received_from, a.location, a.warranty_end,
                ", ".join(f.kind for f in a.open_follow_ups) or None,
                "yes" if a.needs_review else None, a.review_reason, a.source_sheet, a.source_row]
               for a in assets])
        sheet(wb, "Returns & Buyouts",
              ["Device ID", "Model", "Serial Number", "Task", "Person", "Due", "Done", "Completed on",
               "Price (€)", "Accessories", "Original Excel status"],
              [[a.id, a.model, a.serial_number, f.kind, name(f.person), f.due_on,
                "yes" if f.is_done else "no", f.completed_on, eur(f.price_cents), f.accessories,
                f.original_status]
               for a in assets for f in a.follow_ups])
        sheet(wb, "History",
              ["Device ID", "Model", "Serial Number", "Person", "Handed out", "Returned", "Returned on",
               "Accessories"],
              [[a.id, a.model, a.serial_number, name(s.person), s.handed_out_on,
                "yes" if s.is_returned else "no", s.returned_on, s.accessories]
               for a in assets for s in a.assignments])
        sheet(wb, "Notes", ["Device ID", "Model", "Serial Number", "Saved (UTC)", "Note"],
              [[a.id, a.model, a.serial_number, n.created_at, n.text] for a in assets for n in a.notes])

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True,
                     download_name=f"Inventory MUC export {date.today().isoformat()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


if __name__ == "__main__":
    # The reloader runs this file again in a child process; back up only once, in the first run
    if not IS_DEMO and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        saved = backup_database(DATABASE, "start")
        if saved:
            print(f"Backup saved: {saved.name}")
    # 127.0.0.1 = reachable only from this computer (there is no login).
    # use_reloader: the app restarts itself when a .py file changes, so code edits go live right away.
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=True, reloader_type="stat")
