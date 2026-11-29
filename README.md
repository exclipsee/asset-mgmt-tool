# Inventory MUC

A small web app for keeping track of company devices: laptops, phones and accessories. It records who has each device, which devices need to come back, and which ones employees are buying.

It runs on one Mac. Everything is stored in a local SQLite database, so no data goes to any cloud service. Other devices can reach it privately through [Tailscale](https://tailscale.com).

## Features

- **Dashboard:** key numbers (devices in inventory, with colleagues, in stock, open returns, overdue, need checking) and bar charts. Each number and bar opens the matching list.
- **Devices:** search and filter by category, holder, status or "check data". Hand devices out, record returns, add notes.
- **Bulk actions:** tick several devices to record returns, set location or status, or mark them as checked in one go.
- **People:** everything a person has, owes or gave back. Fix names, and merge duplicate names (the app suggests likely pairs).
- **Open tasks:** all open returns and buyouts in one list, overdue first.
- **Excel import:** reads the original inventory spreadsheet. Unclear rows are imported and flagged for checking rather than dropped.
- **Excel export:** downloads devices, tasks, history and notes as one spreadsheet.
- **Backups:** a copy of the database is saved on every start, and the newest 30 are kept.
- **Remote access:** password login for other devices on your Tailscale network. The Mac that runs the app needs no login.
- **Look:** light and dark mode follow the system setting.

## Getting started

You need a Mac with Python 3.11 or newer.

```bash
git clone https://github.com/exclipsee/asset-mgmt-tool.git
cd asset-mgmt-tool
```

Then double-click **Inventory MUC.app**. The first start sets everything up, which takes about a minute, then opens <http://127.0.0.1:5050> in your browser. To stop the app, quit it from the Dock.

**To run it from the Terminal instead:**

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

### Importing the inventory spreadsheet

The import first does a dry run, which reports what it would import and saves nothing. It also cross-checks its counts against the spreadsheet's Dashboard sheet.

```bash
.venv/bin/python import_excel.py "Inventory MUC.xlsx"            # dry run
.venv/bin/python import_excel.py "Inventory MUC.xlsx" --save     # the real import
```

Adding `--replace` imports over an existing database. This throws away changes made in the app, so the old database is backed up first.

### Trying it with made-up data

```bash
.venv/bin/python seed.py                          # creates demo.db with 5 made-up devices
ASSET_DB=demo.db .venv/bin/python app.py
```

## Remote access with Tailscale

1. Install Tailscale on the Mac that runs the app and on your other devices, and sign in with the same account on all of them.
2. On the app's Mac, publish the app to your Tailscale network: `tailscale serve --bg --https=443 http://127.0.0.1:5050`
3. In the app, open **Remote access** and set a password.

Other devices then open `https://<mac-name>.<tailnet>.ts.net` and log in. It only works while the app's Mac is awake and the app is running.

## Where the data lives

| What | Where |
|---|---|
| Database | `data/inventory.db` |
| Backups | `data/backups/` |
| Remote password (stored as a hash only) | `data/remote_password` |

The whole `data/` folder is excluded from Git, so real names and device records never end up in the repository.

**To restore a backup:** quit the app, copy a backup over `data/inventory.db`, and start the app again.

## Project layout

| File | Purpose |
|---|---|
| `app.py` | The web app: pages, forms, login, export |
| `models.py` | Database tables: devices, people, assignments, tasks, notes |
| `import_excel.py` | Spreadsheet import with dry run and checks |
| `storage.py` | Database location and backups |
| `templates/`, `static/` | Page layouts and styles |
| `inventory.sh` | Starts and stops the app in the background |
| `Inventory MUC.app` | Mac launcher; quitting it stops the app |
| `seed.py`, `demo.py` | Made-up demo data and a small console demo |

Built with Flask, SQLAlchemy and openpyxl.
