from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from urllib.parse import quote
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from budget import categorize, importer, quicken, store, transfers
from budget.models import ReadResult
from budget.readers import desjardins_compte_pdf, qfx, qif, visa_desjardins_pdf

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


def money(value, cents: bool = False) -> str:
    """Montant au format canadien français : « -1 234,56 $ »."""
    v = store.from_cents(value) if cents else Decimal(value)
    s = f"{abs(v):,.2f}".replace(",", " ").replace(".", ",")
    return f"{'-' if v < 0 else ''}{s} $"


TEMPLATES.env.filters["money"] = money
TEMPLATES.env.filters["cents"] = lambda v, cur="CAD": money(v, cents=True) + ("" if cur == "CAD" else f"\u00a0{cur[:2]}")

NATURES = {"asset": "Actif", "liability": "Passif (carte de crédit, prêt)"}
KINDS = {"imported": "Importé (relevés)", "manual": "Manuel (sans relevé)"}
CURRENCIES = {"CAD": "Dollar canadien", "USD": "Dollar américain"}
# Formats dont l'identifiant de compte est un vrai numéro de compte bancaire.
ACCOUNT_NUMBER_FORMATS = {desjardins_compte_pdf.FORMAT, visa_desjardins_pdf.FORMAT, qfx.FORMAT}
STATUS = {"new": "Nouvelle", "duplicate": "Déjà présente", "probable": "Doublon probable"}


def default_db_path() -> Path:
    if os.environ.get("BUDGET_DB"):
        return Path(os.environ["BUDGET_DB"])
    folder = Path.home() / "Budget"
    folder.mkdir(exist_ok=True)
    return folder / "budget.sqlite"


def read_file(path: Path) -> list[ReadResult]:
    if desjardins_compte_pdf.sniff(path):
        return desjardins_compte_pdf.read(path)
    if visa_desjardins_pdf.sniff(path):
        return [visa_desjardins_pdf.read(path)]
    if qfx.sniff(path):
        return qfx.read(path)
    if qif.sniff(path):
        return [qif.read(path)]
    raise ValueError("Format non reconnu : relevé PDF Desjardins (Visa ou compte), QIF ou QFX attendus.")


def create_app(db_path: str | Path | None = None) -> FastAPI:
    app = FastAPI(title="Budget", docs_url=None, redoc_url=None)
    db = store.connect(db_path or default_db_path())
    pending: dict[str, list[importer.Preview]] = {}
    pending_files: dict[str, tuple[list[ReadResult], str, str]] = {}

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        ctx.setdefault("accounts", store.accounts_with_balance(db))
        return TEMPLATES.TemplateResponse(request, name, ctx)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        accounts = store.accounts_with_balance(db)
        assets = sum(a["balance_cents"] for a in accounts if a["nature"] == "asset" and a["currency"] == "CAD")
        liabilities = sum(a["balance_cents"] for a in accounts if a["nature"] == "liability" and a["currency"] == "CAD")
        foreign: dict[str, int] = {}
        for a in accounts:
            if a["currency"] != "CAD":
                foreign[a["currency"]] = foreign.get(a["currency"], 0) + a["balance_cents"]
        imports = db.execute(
            "SELECT i.*, a.name AS account, COUNT(t.id) AS n FROM imports i JOIN accounts a ON a.id = i.account_id"
            " LEFT JOIN transactions t ON t.import_id = i.id GROUP BY i.id ORDER BY i.id DESC LIMIT 8"
        ).fetchall()
        return page(request, "dashboard.html", accounts=accounts, net=assets + liabilities, foreign=foreign,
                    imports=imports)

    @app.get("/comptes/nouveau", response_class=HTMLResponse)
    def new_account(request: Request):
        return page(request, "account_form.html", natures=NATURES, kinds=KINDS, error=None, form={})

    @app.post("/comptes/nouveau")
    def create_account(request: Request, name: str = Form(...), kind: str = Form("imported"),
                       nature: str = Form("asset"), opening: str = Form("0"), opening_date: str = Form("")):
        form = dict(name=name, kind=kind, nature=nature, opening=opening, opening_date=opening_date)
        try:
            amount = Decimal(opening.replace(" ", "").replace(" ", "").replace(",", ".") or "0")
            store.create_account(db, name.strip(), kind, nature, amount, opening_date or None)
        except (InvalidOperation, ValueError):
            return page(request, "account_form.html", natures=NATURES, kinds=KINDS, form=form,
                        error="Solde d'ouverture invalide.")
        except Exception:
            return page(request, "account_form.html", natures=NATURES, kinds=KINDS, form=form,
                        error="Un compte porte déjà ce nom.")
        return RedirectResponse("/", status_code=303)

    @app.get("/comptes/{account_id}", response_class=HTMLResponse)
    def edit_account(request: Request, account_id: int):
        acct = next((a for a in store.accounts_with_balance(db) if a["id"] == account_id), None)
        if acct is None:
            return RedirectResponse("/", status_code=303)
        return page(request, "account_edit.html", acct=acct, natures=NATURES, currencies=CURRENCIES, error=None)

    @app.post("/comptes/{account_id}")
    def save_account(request: Request, account_id: int, name: str = Form(...), nature: str = Form("asset"),
                     currency: str = Form("CAD"), value: str = Form(""), value_date: str = Form("")):
        acct = next((a for a in store.accounts_with_balance(db) if a["id"] == account_id), None)
        if acct is None:
            return RedirectResponse("/", status_code=303)
        def fail(msg):
            return page(request, "account_edit.html", acct=acct, natures=NATURES, currencies=CURRENCIES, error=msg)
        if nature not in NATURES or currency not in CURRENCIES:
            return fail("Valeur invalide.")
        amount = None
        if value.strip():
            try:
                amount = Decimal(value.replace(" ", "").replace("\u00a0", "").replace("$", "").replace(",", ".") )
            except InvalidOperation:
                return fail("Valeur invalide.")
            if not value_date:
                return fail("Indiquez la date de la valeur.")
        try:
            store.update_account(db, account_id, name.strip(), nature, currency, amount, value_date or None)
        except Exception:
            return fail("Un compte porte déjà ce nom.")
        return RedirectResponse("/", status_code=303)

    @app.get("/importer", response_class=HTMLResponse)
    def import_form(request: Request, compte: int | None = None):
        return page(request, "import_form.html", selected=compte, error=None)

    @app.post("/importer", response_class=HTMLResponse)
    async def import_preview(request: Request, account_id: int = Form(...), file: UploadFile = File(...)):
        suffix = Path(file.filename or "releve").suffix
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(await file.read())
            path = Path(tmp.name)
        try:
            results = read_file(path)
            digest = importer.sha256(path)
        except Exception as exc:  # fichier illisible : on l'explique au lieu d'échouer
            return page(request, "import_form.html", selected=account_id, error=f"Lecture impossible : {exc}")
        finally:
            path.unlink(missing_ok=True)
        name = file.filename or "relevé"
        if len(results) == 1:
            return show_preview(request, [importer.preview(db, account_id, results[0], name, digest)])
        # Plusieurs comptes dans le même relevé : on demande où va chacun.
        token = secrets.token_urlsafe(16)
        pending_files[token] = (results, name, digest)
        by_external = {a["external_id"]: a["id"] for a in db.execute(
            "SELECT id, external_id FROM accounts WHERE external_id IS NOT NULL AND closed = 0")}
        choices = [str(by_external[r.account_id]) if r.account_id in by_external
                   else ("skip" if not r.transactions else "") for r in results]
        return page(request, "import_accounts.html", results=results, choices=choices, token=token, file_name=name)

    def show_preview(request: Request, pvs: list[importer.Preview]) -> HTMLResponse:
        token = secrets.token_urlsafe(16)
        pending[token] = pvs
        names = {a["id"]: a["name"] for a in db.execute("SELECT id, name FROM accounts")}
        items = [(pv, pv.new_account["name"] if pv.new_account else names.get(pv.account_id, "?")) for pv in pvs]
        return page(request, "import_preview.html", items=items, token=token, status=STATUS)

    @app.post("/importer/comptes", response_class=HTMLResponse)
    async def import_accounts(request: Request):
        form = await request.form()
        item = pending_files.pop(str(form.get("token")), None)
        if item is None:
            return RedirectResponse("/importer", status_code=303)
        results, name, digest = item
        taken = {a["name"] for a in db.execute("SELECT name FROM accounts")}
        pvs = []
        for i, r in enumerate(results):
            choice = str(form.get(f"account_{i}", "skip"))
            if choice == "skip":
                continue
            if choice == "new":
                label = r.account_name or r.account_id or f"Compte {i + 1}"
                new_name, n = label, 2
                while new_name in taken:
                    new_name, n = f"{label} {n}", n + 1
                taken.add(new_name)
                pv = importer.preview(db, 0, r, name, digest)
                pv.new_account = {"name": new_name, "nature": r.nature or "asset",
                                  "opening": r.opening_balance or Decimal(0),
                                  "opening_date": r.period_start and r.period_start.isoformat(),
                                  "external_id": r.account_id}
            else:
                pv = importer.preview(db, int(choice), r, name, digest)
            pvs.append(pv)
        if not pvs:
            return page(request, "import_form.html", selected=None, error="Aucun compte choisi : rien à importer.")
        return show_preview(request, pvs)

    @app.post("/importer/confirmer")
    async def import_commit(request: Request):
        form = await request.form()
        pvs = pending.pop(str(form.get("token")), None)
        if pvs is None:
            return RedirectResponse("/importer", status_code=303)
        import_ids = []
        for n, pv in enumerate(pvs):
            if pv.new_account:
                a = pv.new_account
                pv.account_id = store.create_account(db, a["name"], "imported", a["nature"], a["opening"],
                                                     a["opening_date"], a["external_id"])
            elif pv.result.account_id and pv.result.format in ACCOUNT_NUMBER_FORMATS:
                # Retenir le numéro de compte du relevé pour proposer ce compte la prochaine fois.
                with db:
                    db.execute("UPDATE accounts SET external_id = ? WHERE id = ? AND external_id IS NULL",
                               (pv.result.account_id, pv.account_id))
            keep = {int(k.rsplit("_", 1)[1]) for k in form.keys() if k.startswith(f"keep_{n}_")}
            import_ids.append(importer.commit(db, pv, keep))
        if len(import_ids) == 1:
            return RedirectResponse(f"/transactions?import_id={import_ids[0]}", status_code=303)
        return RedirectResponse("/", status_code=303)

    @app.post("/imports/{import_id}/annuler")
    def import_undo(import_id: int):
        importer.undo(db, import_id)
        return RedirectResponse("/", status_code=303)

    pending_quicken: dict[str, tuple] = {}

    @app.get("/quicken", response_class=HTMLResponse)
    def quicken_form(request: Request):
        return page(request, "quicken_form.html", error=None)

    @app.post("/quicken", response_class=HTMLResponse)
    async def quicken_preview(request: Request, file: UploadFile = File(...), date_order: str = Form("")):
        data = await file.read()
        try:
            parsed = qif.read_text(qif.decode(data), date_order=date_order or None)
        except Exception as exc:
            return page(request, "quicken_form.html", error=f"Lecture impossible : {exc}")
        if not parsed.transactions:
            return page(request, "quicken_form.html", error="Aucune transaction trouvée : est-ce bien un export QIF de Quicken ?")
        token = secrets.token_urlsafe(16)
        pending_quicken[token] = (parsed, file.filename or "quicken.qif", hashlib.sha256(data).hexdigest(), data)
        return page(request, "quicken_preview.html", q=parsed, token=token, summary=quicken.summarize(parsed),
                    file_name=file.filename)

    @app.post("/quicken/ordre", response_class=HTMLResponse)
    def quicken_reorder(request: Request, token: str = Form(...), date_order: str = Form(...)):
        item = pending_quicken.pop(token, None)
        if item is None:
            return RedirectResponse("/quicken", status_code=303)
        _, name, digest, data = item
        parsed = qif.read_text(qif.decode(data), date_order=date_order)
        token = secrets.token_urlsafe(16)
        pending_quicken[token] = (parsed, name, digest, data)
        return page(request, "quicken_preview.html", q=parsed, token=token, summary=quicken.summarize(parsed),
                    file_name=name)

    @app.post("/quicken/confirmer", response_class=HTMLResponse)
    def quicken_commit(request: Request, token: str = Form(...)):
        item = pending_quicken.pop(token, None)
        if item is None:
            return RedirectResponse("/quicken", status_code=303)
        parsed, name, digest, _ = item
        report = quicken.migrate(db, parsed, name, digest)
        return page(request, "quicken_report.html", report=report, summary=quicken.summarize(parsed))

    @app.get("/transactions", response_class=HTMLResponse)
    def transactions(request: Request, compte: int | None = None, q: str = "", import_id: int | None = None,
                     statut: str = "", virements: int | None = None, ambigus: int | None = None):
        where, args = [], []
        if statut == "a_verifier":
            where.append("t.status != 'confirmed' AND t.transfer_id IS NULL")
        if compte:
            where.append("t.account_id = ?"); args.append(compte)
        if import_id:
            where.append("t.import_id = ?"); args.append(import_id)
        if q:
            where.append("(t.payee LIKE ? OR t.memo LIKE ?)"); args += [f"%{q}%", f"%{q}%"]
        sql = ("SELECT t.*, a.name AS account,"
               " (SELECT COUNT(*) FROM splits s WHERE s.transaction_id = t.id) AS n_splits,"
               " (SELECT COALESCE(p.name || ' : ', '') || c.name FROM splits s JOIN categories c ON c.id = s.category_id"
               "  LEFT JOIN categories p ON p.id = c.parent_id WHERE s.transaction_id = t.id LIMIT 1) AS category,"
               " (SELECT a2.name FROM transactions o JOIN accounts a2 ON a2.id = o.account_id"
               "  WHERE o.id = t.transfer_id) AS transfer_with,"
               " (SELECT a3.name FROM accounts a3 WHERE a3.id = t.transfer_account_id) AS transfer_pending"
               " FROM transactions t JOIN accounts a ON a.id = t.account_id"
               + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY t.date DESC, t.id DESC LIMIT 500")
        rows = db.execute(sql, args).fetchall()
        total = sum(r["amount_cents"] for r in rows)
        to_review = db.execute("SELECT COUNT(*) FROM transactions WHERE status != 'confirmed'"
                               " AND transfer_id IS NULL").fetchone()[0]
        return page(request, "transactions.html", rows=rows, total=total, compte=compte, q=q, import_id=import_id,
                    statut=statut, to_review=to_review, linked=virements, ambiguous=ambigus, sources=categorize.SOURCES,
                    category_list=sorted(categorize.category_paths(db).values(), key=str.lower),
                    back=str(request.url.path) + ("?" + request.url.query if request.url.query else ""))

    def _safe_back(back: str) -> str:
        return back if back.startswith("/transactions") else "/transactions"

    @app.post("/transactions/confirmer")
    async def confirm_shown(request: Request):
        form = await request.form()
        ids = [int(i) for i in form.getlist("ids") if str(i).isdigit()]
        categorize.confirm(db, ids)
        return RedirectResponse(_safe_back(str(form.get("back", ""))), status_code=303)

    def transfer_target(typed: str):
        """Compte visé si le texte tapé désigne un virement, sinon None (« unknown » : compte introuvable).

        « Virement : Visa » (proposé dans la liste), un nom de compte seul, ou « [Visa] » comme
        dans Quicken. Une catégorie qui porte exactement ce nom garde la priorité.
        """
        bracket = re.fullmatch(r"\[\s*(.*?)\s*\]", typed)
        if bracket:
            return find_account(bracket[1]) or "unknown"
        if not typed or categorize.find_or_create_category(db, typed) is not None:
            return None
        prefixed = re.fullmatch(r"virement\s*:\s*(.+)", typed, re.IGNORECASE)
        if prefixed:
            return find_account(prefixed[1]) or "unknown"
        rows = db.execute("SELECT id, name FROM accounts WHERE closed = 0").fetchall()
        return next((a for a in rows if a["name"].casefold() == typed.casefold()), None)

    def find_account(name: str):
        """Compte nommé entre crochets : nom exact, sinon seul compte dont le nom commence ainsi."""
        rows = db.execute("SELECT id, name FROM accounts WHERE closed = 0").fetchall()
        key = name.casefold()
        exact = [a for a in rows if a["name"].casefold() == key]
        prefix = [a for a in rows if a["name"].casefold().startswith(key)]
        return exact[0] if exact else (prefix[0] if len(prefix) == 1 and key else None)

    @app.post("/api/transactions/{tx_id}/categorie")
    async def api_set_category(tx_id: int, request: Request):
        body = await request.json()
        t = db.execute("SELECT id, transfer_id FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if t is None or t["transfer_id"]:
            return JSONResponse({"error": "Transaction introuvable ou virement."}, status_code=400)
        typed = str(body.get("category", "")).strip()
        acct = transfer_target(typed)
        if acct == "unknown":
            return JSONResponse({"error": "Compte inconnu : " + typed}, status_code=400)
        if acct is not None:
            result = transfers.to_account(db, tx_id, acct["id"])
            if result == "choose":
                return {"ok": True, "choose": f"/transactions/{tx_id}?choisir=1"}
            if result == "error":
                return JSONResponse({"error": "Un virement doit aller vers un autre compte."}, status_code=400)
            label = f"Virement : {acct['name']}" + (" (en attente)" if result == "pending" else "")
            return {"ok": True, "transfer": label, "pending": result == "pending"}
        if not typed:
            categorize.set_category(db, tx_id, None)
            return {"ok": True, "category": "", "updated": []}
        cid = categorize.find_or_create_category(db, typed, create=bool(body.get("create")))
        if cid is None:
            return JSONResponse({"unknown": True}, status_code=404)
        others = categorize.recategorize(db, tx_id, cid)
        return {"ok": True, "category": categorize.category_paths(db)[cid], "updated": others}

    @app.post("/api/transactions/{tx_id}/confirmer")
    def api_confirm(tx_id: int):
        return {"ok": categorize.confirm(db, [tx_id]) == 1}

    @app.post("/categoriser")
    def run_categorizer(back: str = Form("/transactions")):
        categorize.apply(db)
        return RedirectResponse(_safe_back(back), status_code=303)

    @app.get("/transactions/{tx_id}", response_class=HTMLResponse)
    def edit_transaction(request: Request, tx_id: int, back: str = "/transactions"):
        t = db.execute("SELECT t.*, a.name AS account FROM transactions t JOIN accounts a ON a.id = t.account_id"
                       " WHERE t.id = ?", (tx_id,)).fetchone()
        if t is None:
            return RedirectResponse("/transactions", status_code=303)
        splits = db.execute("SELECT * FROM splits WHERE transaction_id = ?", (tx_id,)).fetchall()
        key = categorize.merchant_key(t["payee"], t["memo"])
        similar = [r["id"] for r in db.execute(
            "SELECT id, payee, memo FROM transactions WHERE status != 'confirmed' AND transfer_id IS NULL AND id != ?",
            (tx_id,)) if categorize.same_merchant(key, categorize.merchant_key(r["payee"], r["memo"]))]
        paths = categorize.category_paths(db)
        partner = db.execute("SELECT t.*, a.name AS account FROM transactions t JOIN accounts a ON a.id = t.account_id"
                             " WHERE t.id = ?", (t["transfer_id"],)).fetchone() if t["transfer_id"] else None
        pending = db.execute("SELECT name FROM accounts WHERE id = ?",
                             (t["transfer_account_id"],)).fetchone() if t["transfer_account_id"] else None
        matches = [] if partner else transfers.candidates(db, t, transfers.MANUAL_DAYS, open_only=False)
        others = db.execute("SELECT id, name, kind FROM accounts WHERE id != ? AND closed = 0 ORDER BY name",
                            (t["account_id"],)).fetchall()
        return page(request, "transaction_edit.html", t=t, splits=splits, key=key, similar=len(similar),
                    partner=partner, pending=pending and pending["name"], matches=matches, others=others,
                    choose=request.query_params.get("choisir") == "1",
                    categories=sorted(paths.items(), key=lambda kv: kv[1].lower()),
                    current=splits[0]["category_id"] if len(splits) == 1 else None,
                    sources=categorize.SOURCES, back=_safe_back(back))

    @app.post("/transactions/{tx_id}")
    def save_transaction(tx_id: int, category_id: str = Form(""), remember: str = Form(""),
                         similar: str = Form(""), back: str = Form("/transactions")):
        t = db.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if t is None or not category_id.isdigit():
            return RedirectResponse(_safe_back(back), status_code=303)
        cat = int(category_id)
        categorize.set_category(db, tx_id, cat)
        key = categorize.merchant_key(t["payee"], t["memo"])
        if remember and key:
            with db:
                categorize.add_rule(db, {"merchant": key}, cat)
        if similar and key:
            for r in db.execute("SELECT id, payee, memo FROM transactions WHERE status != 'confirmed'"
                                " AND transfer_id IS NULL").fetchall():
                if categorize.same_merchant(key, categorize.merchant_key(r["payee"], r["memo"])):
                    categorize.set_category(db, r["id"], cat)
        return RedirectResponse(_safe_back(back), status_code=303)

    @app.post("/transactions/{tx_id}/virement")
    def make_transfer(tx_id: int, with_tx: str = Form(""), account_id: str = Form(""),
                      back: str = Form("/transactions")):
        back = _safe_back(back)
        if with_tx.isdigit():
            t = db.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            ok = t is not None and any(
                c["id"] == int(with_tx) for c in transfers.candidates(db, t, transfers.MANUAL_DAYS, open_only=False))
            if ok:
                transfers.link(db, tx_id, int(with_tx))
        elif account_id.isdigit():
            if transfers.to_account(db, tx_id, int(account_id)) == "choose":
                return RedirectResponse(f"/transactions/{tx_id}?choisir=1&back={quote(back)}", status_code=303)
        return RedirectResponse(back, status_code=303)

    @app.post("/transactions/{tx_id}/defaire-virement")
    def undo_transfer(tx_id: int, back: str = Form("/transactions")):
        transfers.unlink(db, tx_id)
        return RedirectResponse(f"/transactions/{tx_id}?back={quote(_safe_back(back))}", status_code=303)

    @app.post("/virements/detecter")
    def detect_transfers():
        linked, ambiguous = transfers.auto_link(db)
        return RedirectResponse(f"/transactions?virements={linked}&ambigus={ambiguous}", status_code=303)

    @app.post("/categories/depart")
    def starter_categories(back: str = Form("/transactions")):
        categorize.create_starter_categories(db)
        return RedirectResponse(back if back.startswith("/") else "/", status_code=303)

    @app.get("/regles", response_class=HTMLResponse)
    def rules(request: Request):
        paths = categorize.category_paths(db)
        rows = []
        for r in db.execute("SELECT * FROM rules ORDER BY priority, id"):
            cond, action = json.loads(r["conditions"]), json.loads(r["action"])
            rows.append(dict(id=r["id"], merchant=cond.get("merchant") or cond.get("contains", ""),
                             category=paths.get(action.get("category_id"), "?"),
                             source=categorize.SOURCES.get(r["source"], r["source"])))
        return page(request, "rules.html", rules=rows)

    @app.post("/regles/{rule_id}/supprimer")
    def delete_rule(rule_id: int):
        with db:
            db.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
        return RedirectResponse("/regles", status_code=303)

    return app


def main() -> None:  # pragma: no cover - lancement manuel
    import threading
    import webbrowser

    import uvicorn

    port = int(os.environ.get("BUDGET_PORT", "8765"))
    url = f"http://127.0.0.1:{port}"
    print(f"Budget : {url}  (données : {default_db_path()})")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # 127.0.0.1 : l'application n'est accessible que depuis cet ordinateur.
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":  # pragma: no cover
    main()
