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
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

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
)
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
        target = url_for("asset_list")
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
    return redirect(url_for("asset_detail", asset_id=asset.id))


# ---------- device list ----------

@app.route("/")
def asset_list():
    # Values from the address bar, for example /?q=think&category=Laptop
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    attention = request.args.get("attention") == "1"
    lifecycle = request.args.get("lifecycle", "")

    with Session(engine) as session:
        query = select(Asset).order_by(Asset.category, Asset.model, Asset.id)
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

        assets = session.scalars(query).all()
        if attention:
            assets = [a for a in assets if a.needs_review]

        # Render while the session is open, so related records can still be loaded
        return render_template(
            "list.html", assets=assets, categories=all_categories(session), q=q,
            category=category, attention=attention, lifecycle=lifecycle,
        )


# ---------- open follow-ups ----------

@app.route("/follow-ups")
def follow_up_list():
    kind = request.args.get("kind", "")
    q = request.args.get("q", "").strip()
    with Session(engine) as session:
        query = select(FollowUp).where(FollowUp.is_done.is_(False))
        if kind in FOLLOW_UP_KINDS:
            query = query.where(FollowUp.kind == kind)
        if q:
            query = query.where(or_(
                FollowUp.person.has(Person.name.icontains(q, autoescape=True)),
                FollowUp.asset.has(Asset.model.icontains(q, autoescape=True)),
                FollowUp.asset.has(Asset.serial_number.icontains(q, autoescape=True)),
            ))
        items = session.scalars(query).all()
        # Overdue first, then by due date, then the ones without a date
        items.sort(key=lambda f: (f.due_on is None, f.due_on or date.max,
                                  f.person.name.casefold() if f.person else ""))
        return render_template("follow_ups.html", items=items, kind=kind, q=q)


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


@app.post("/assets/<int:asset_id>/hand-out")
def hand_out(asset_id):
    with Session(engine) as session:
        asset = get_asset(session, asset_id)
        try:
            if asset.current_holder:
                raise FormError(f"{asset.current_holder.name} still has this device. Record the return first.")
            name = text_field("person", required=True, label="Person")
            handed_out_on = date_field("handed_out_on", "Date") or date.today()
            due = date_field("return_due", "Return due")
            accessories = text_field("accessories")
        except FormError as e:
            flash(str(e), "warn")
            return back_to(asset)
        person = find_or_create_person(session, name)
        asset.assignments.append(Assignment(person=person, handed_out_on=handed_out_on,
                                            accessories=accessories))
        if due:
            asset.follow_ups.append(FollowUp(kind="return", person=person, due_on=due,
                                             accessories=accessories))
        if asset.lifecycle != "active":
            asset.lifecycle = "active"
        session.commit()
        flash(f"Handed out to {person.name}.", "ok")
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
            if current.handed_out_on and returned_on < current.handed_out_on:
                raise FormError("The return date is before the handout date.")
        except FormError as e:
            flash(str(e), "warn")
            return back_to(asset)
        current.is_returned, current.returned_on = True, returned_on
        closed = 0
        if request.form.get("close_tasks") == "on":
            for f in asset.open_follow_ups:
                if f.kind == "return" and f.person in (current.person, None):
                    f.is_done, f.completed_on = True, returned_on
                    closed += 1
        if note := text_field("note"):
            asset.notes.append(Note(text=note))
        session.commit()
        flash(f"Return from {current.person.name} recorded"
              + (f", {closed} return task closed." if closed else "."), "ok")
        return back_to(asset)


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
    if not IS_DEMO:
        saved = backup_database(DATABASE, "start")
        if saved:
            print(f"Backup saved: {saved.name}")
    # 127.0.0.1 = reachable only from this computer (there is no login)
    app.run(host="127.0.0.1", port=PORT, debug=False)
