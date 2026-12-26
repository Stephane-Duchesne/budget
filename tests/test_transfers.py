from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient

from budget import importer, store, transfers
from budget.models import ReadResult, Transaction
from budget.web.app import create_app


def setup(tmp_path):
    db = store.connect(tmp_path / "t.sqlite")
    chq = store.create_account(db, "Chèques")
    visa = store.create_account(db, "Visa", nature="liability")
    marge = store.create_account(db, "Marge", nature="liability")
    return db, chq, visa, marge


def add(db, account, rows, name="releve"):
    r = ReadResult(format="test", transactions=[
        Transaction(date=date(2026, 11, d), amount=Decimal(a), payee=p) for d, a, p in rows])
    pv = importer.preview(db, account, r, name, name)
    return importer.commit(db, pv)


def pair(db, payee):
    t = db.execute("SELECT * FROM transactions WHERE payee = ?", (payee,)).fetchone()
    other = t["transfer_id"] and db.execute("SELECT * FROM transactions WHERE id = ?", (t["transfer_id"],)).fetchone()
    return t, other


def test_liaison_automatique_a_l_import(tmp_path):
    db, chq, visa, _ = setup(tmp_path)
    add(db, chq, [(2, "-2800.00", "Paiement facture Visa"), (4, "-50.00", "Pharmacie")], "chq")
    add(db, visa, [(3, "2800.00", "PAIEMENT CAISSE"), (4, "-12.00", "Café")], "visa")

    t, other = pair(db, "Paiement facture Visa")
    assert other["payee"] == "PAIEMENT CAISSE" and other["transfer_id"] == t["id"]
    assert t["status"] == other["status"] == "confirmed"
    assert pair(db, "Pharmacie")[1] is None


def test_plusieurs_contreparties_on_ne_devine_pas(tmp_path):
    db, chq, visa, marge = setup(tmp_path)
    add(db, visa, [(2, "100.00", "Paiement A")], "visa")
    add(db, marge, [(3, "100.00", "Paiement B")], "marge")
    add(db, chq, [(2, "-100.00", "Virement")], "chq")
    t, other = pair(db, "Virement")
    assert other is None
    linked, ambiguous = transfers.auto_link(db)
    assert linked == 0 and ambiguous >= 1
    # Le choix de l'utilisateur, parmi les contreparties proposées
    found = transfers.candidates(db, t, transfers.MANUAL_DAYS, open_only=False)
    assert {c["payee"] for c in found} == {"Paiement A", "Paiement B"}
    transfers.link(db, t["id"], found[0]["id"])
    assert pair(db, "Virement")[1] is not None


def test_historique_verifie_intact_et_detection_apres_coup(tmp_path):
    db, chq, visa, _ = setup(tmp_path)
    add(db, chq, [(2, "-75.00", "Ancien virement")], "chq")
    db.execute("UPDATE transactions SET status = 'confirmed'")   # déjà vérifiée (historique)
    db.commit()
    add(db, visa, [(2, "75.00", "Remboursement")], "visa")
    assert pair(db, "Remboursement")[1] is None
    # Relevés importés avant la détection : le bouton les lie sans réimport.
    db.execute("UPDATE transactions SET status = 'to_categorize'")
    db.commit()
    assert transfers.auto_link(db) == (1, 0)


def test_defaire_et_annuler_un_import(tmp_path):
    db, chq, visa, _ = setup(tmp_path)
    add(db, chq, [(2, "-20.00", "Paiement")], "chq")
    imp = add(db, visa, [(2, "20.00", "Reçu")], "visa")
    t, other = pair(db, "Paiement")
    transfers.unlink(db, t["id"])
    t, other = pair(db, "Paiement")
    assert other is None and t["status"] == "to_categorize"
    assert pair(db, "Reçu")[0]["transfer_id"] is None

    transfers.link(db, t["id"], pair(db, "Reçu")[0]["id"])
    importer.undo(db, imp)
    t, _ = pair(db, "Paiement")
    assert t["transfer_id"] is None and t["status"] == "to_categorize"


def test_virement_en_attente_puis_lie(tmp_path):
    db, chq, visa, _ = setup(tmp_path)
    add(db, chq, [(2, "-300.00", "Paiement facture")], "chq")
    t, _ = pair(db, "Paiement facture")
    assert transfers.to_account(db, t["id"], visa) == "pending"
    add(db, visa, [(3, "300.00", "PAIEMENT CAISSE")], "visa")
    t, other = pair(db, "Paiement facture")
    assert other["payee"] == "PAIEMENT CAISSE" and t["transfer_account_id"] is None


def test_compte_manuel_contrepartie_creee_puis_retiree(tmp_path):
    db, chq, *_ = setup(tmp_path)
    reer = store.create_account(db, "REER", kind="manual")
    add(db, chq, [(2, "-500.00", "Cotisation")], "chq")
    t, _ = pair(db, "Cotisation")
    assert transfers.to_account(db, t["id"], reer) == "created"
    _, other = pair(db, "Cotisation")
    assert other["account_id"] == reer and other["amount_cents"] == 50000
    transfers.unlink(db, t["id"])
    assert db.execute("SELECT COUNT(*) FROM transactions WHERE account_id = ?", (reer,)).fetchone()[0] == 0


def test_ecran_de_la_transaction(tmp_path):
    client = TestClient(create_app(tmp_path / "t.sqlite"))
    for name, nature in (("Chèques", "asset"), ("Visa", "liability"), ("Marge", "liability")):
        client.post("/comptes/nouveau", data={"name": name, "kind": "imported", "nature": nature, "opening": "0"})
    db = store.connect(tmp_path / "t.sqlite")
    add(db, 2, [(2, "100.00", "Paiement A")], "visa")
    add(db, 3, [(3, "100.00", "Paiement B")], "marge")
    add(db, 1, [(2, "-100.00", "Virement")], "chq")

    page = client.get("/transactions/3").text
    assert "Paiement A" in page and "Paiement B" in page and "Lier en virement" in page
    # Choisir un compte où deux transactions conviennent renvoie au choix.
    client.post("/transactions/3/virement", data={"with_tx": "2", "back": "/transactions"})
    assert '<span class="tag">Virement : Marge' in client.get("/transactions").text
    page = client.get("/transactions/3").text
    assert "Défaire le virement" in page
    client.post("/transactions/3/defaire-virement", data={"back": "/transactions"})
    assert '<span class="tag">Virement : Marge' not in client.get("/transactions").text

    r = client.post("/virements/detecter")
    assert "0 virement lié" in r.text and "plusieurs contreparties" in r.text


def test_compte_entre_crochets_comme_quicken(tmp_path):
    client = TestClient(create_app(tmp_path / "t.sqlite"))
    for name, nature in (("Chèques", "asset"), ("Visa Desjardins", "liability")):
        client.post("/comptes/nouveau", data={"name": name, "kind": "imported", "nature": nature, "opening": "0"})
    db = store.connect(tmp_path / "t.sqlite")
    add(db, 1, [(2, "-40.00", "Paiement"), (5, "-9.00", "Autre")], "chq")
    db.execute("UPDATE transactions SET status = 'confirmed'")   # pas de liaison automatique
    db.commit()
    add(db, 2, [(3, "40.00", "PAIEMENT CAISSE")], "visa")

    assert "Virement : Visa Desjardins" in client.get("/transactions").text   # proposé dans la liste

    r = client.post("/api/transactions/1/categorie", json={"category": "visa desjardins"})
    assert r.json() == {"ok": True, "transfer": "Virement : Visa Desjardins", "pending": False}
    assert pair(db, "Paiement")[1]["payee"] == "PAIEMENT CAISSE"

    # « Virement : » + début du nom ; sans contrepartie, le virement attend le relevé.
    r = client.post("/api/transactions/2/categorie", json={"category": "Virement : Visa"})
    assert r.json()["pending"] is True
    # Les crochets de Quicken marchent aussi.
    client.post("/transactions/2/defaire-virement", data={"back": "/transactions"})
    assert client.post("/api/transactions/2/categorie", json={"category": "[Visa]"}).json()["pending"] is True

    r = client.post("/api/transactions/2/categorie", json={"category": "Virement : Inconnu"})
    assert r.status_code == 400 and "Compte inconnu" in r.json()["error"]
    # Une catégorie du même nom qu'un compte reste une catégorie.
    db.execute("INSERT INTO categories (name) VALUES ('Visa Desjardins')")
    db.commit()
    client.post("/api/transactions/2/categorie", json={"category": "Visa Desjardins"})
    assert db.execute("SELECT transfer_account_id FROM transactions WHERE id = 2").fetchone()[0] is None
