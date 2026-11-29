# Inventory MUC

A small inventory app for your own Mac. Only this computer can open it, and there is no login.

## Daily use

Open **Inventory MUC.app**. Your browser opens <http://127.0.0.1:5050>.
To stop it, quit the app: right-click its Dock icon → **Quit**, or press **⌘Q** while it's in front.

To keep it in the Dock, right-click its Dock icon while it's running → **Options** → **Keep in Dock**.
Keep the app in this folder: it starts the files next to it.

## Where your data is

| What | Where |
|---|---|
| The database | `data/inventory.db` |
| Backups (one per start, newest 30 kept) | `data/backups/` |

**To restore a backup:** stop the app, then copy a backup over `data/inventory.db`.

## Importing the Excel file again

This replaces everything, including changes you made in the app. The old database is backed up first.

```
.venv/bin/python import_excel.py ~/Downloads/"Inventory MUC.xlsx"                    # dry run, saves nothing
.venv/bin/python import_excel.py ~/Downloads/"Inventory MUC.xlsx" --save --replace   # the real import
```

## The demo with made-up data

```
.venv/bin/python seed.py
ASSET_DB=demo.db .venv/bin/python app.py
```
