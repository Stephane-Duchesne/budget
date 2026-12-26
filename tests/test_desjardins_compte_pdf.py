from collections import Counter
from datetime import date
from decimal import Decimal

from budget.readers import desjardins_compte_pdf as compte

from conftest import make_line, private_file

# Colonnes : le bord droit des montants tombe sous le bord droit de chaque titre.
DEPOSIT_HEADER = make_line((30, "Date Code Description"), (320, "Frais"), (380, "Retrait"), (450, "Dépôt"), (530, "Solde"))
LOAN_HEADER = make_line((30, "Date Code Description"), (320, "Intérêt"), (380, "Avance"), (430, "Remboursement"), (530, "Solde"))


def amount(text: str, right: float):
    """(x0, texte) pour un montant aligné à droite sur `right`."""
    return (right - 5 * len(text), text)


def statement():
    return [
        make_line((30, "du 1er novembre au 30 novembre 2026")),
        make_line((30, "SJ 999-12345-1")),
        make_line((30, "123456          Page 1 de 1")),
        make_line((30, "EOP"), (150, "COMPTE CHEQUES")),
        DEPOSIT_HEADER,
        make_line((30, "Solde reporté"), amount("100.00", 555)),
        make_line((30, "2 NOV ACH Achat / EPICERIE DU COIN"), amount("40.00", 415), amount("60.00", 555)),
        make_line((30, "3 NOV PWW Paiement facture - AccèsD Internet / Carte")),
        make_line((30, "Visa"), amount("80.00", 415), amount("20.00-", 560)),
        make_line((30, "4 NOV DCV Dépôt provenant de marge de crédit"), amount("20.00", 485), amount("0.00", 555)),
        make_line((30, "5 DEC DI Paie / EMPLOYEUR"), amount("1", 470), amount("000.00", 485), amount("1", 545), amount("000.00", 555)),
        make_line((30, "30 NOV FIX Frais fixes"), amount("9.95", 415), amount("990.05", 555)),
        make_line((30, "ES 1"), (150, "EPARGNE")),
        make_line((30, "Solde reporté"), amount("8.20", 555)),
        make_line((30, "MC 3"), (150, "MARGE ATOUT")),
        LOAN_HEADER,
        make_line((30, "Solde reporté"), amount("1", 545), amount("000.00", 555)),
        make_line((30, "4 NOV DT Avance au compte EOP"), amount("20.00", 415), amount("1", 545), amount("020.00", 555)),
        make_line((30, "30 NOV CT Remboursement automatique / de EOP: 15.00 $"), amount("5.00", 345),
                  amount("10.00", 500), amount("1", 545), amount("010.00", 555)),
        make_line((30, "SOMMAIRE DES FRAIS D'UTILISATION")),
        make_line((30, "EOP"), (150, "COMPTE CHEQUES"), amount("9.95", 555)),
    ]


def test_releve_synthetique():
    eop, es, mc = compte.parse_lines(statement())

    assert eop.account_id == "999-12345-0123456-EOP"
    assert eop.account_name == "Compte cheques (EOP)" and eop.nature == "asset"
    assert (eop.period_start, eop.period_end) == (date(2026, 11, 1), date(2026, 11, 30))
    assert [(t.date, t.amount, t.payee) for t in eop.transactions] == [
        (date(2026, 11, 2), Decimal("-40.00"), "Achat / EPICERIE DU COIN"),
        # Description sur deux lignes, solde négatif (signe moins à la fin)
        (date(2026, 11, 3), Decimal("-80.00"), "Paiement facture - AccèsD Internet / Carte Visa"),
        (date(2026, 11, 4), Decimal("20.00"), "Dépôt provenant de marge de crédit"),
        # Mois postérieur à la fin de la période : année précédente
        (date(2025, 12, 5), Decimal("1000.00"), "Paie / EMPLOYEUR"),
        (date(2026, 11, 30), Decimal("-9.95"), "Frais fixes"),
    ]
    assert eop.transactions[0].memo == "ACH Achat / EPICERIE DU COIN"
    assert eop.opening_balance == Decimal("100.00") and eop.closing_balance == Decimal("990.05")
    assert eop.reconciled and eop.warnings == []

    assert es.account_id.endswith("-ES01") and es.transactions == [] and es.closing_balance == Decimal("8.20")
    assert es.reconciled

    # Marge : dette en négatif ; un remboursement = paiement reçu + intérêts.
    assert mc.nature == "liability" and mc.account_id.endswith("-MC03")
    assert [(t.amount, t.payee) for t in mc.transactions] == [
        (Decimal("-20.00"), "Avance au compte EOP"),
        (Decimal("15.00"), "Remboursement automatique / de EOP"),
        (Decimal("-5.00"), "Intérêts"),
    ]
    assert mc.opening_balance == Decimal("-1000.00") and mc.closing_balance == Decimal("-1010.00")
    assert mc.reconciled and mc.warnings == []


def test_solde_qui_ne_concorde_pas():
    lines = statement()
    # Un retrait lu dans la mauvaise colonne : le solde affiché le révèle.
    lines[6] = make_line((30, "2 NOV ACH Achat / EPICERIE DU COIN"), amount("40.00", 485), amount("60.00", 555))
    eop = compte.parse_lines(lines)[0]
    assert not eop.reconciled
    assert any("Solde différent" in w and "EPICERIE" in w for w in eop.warnings)


def test_novembre_2026():
    results = {r.account_id.rsplit("-", 1)[1]: r for r in compte.read(private_file("compte-2026-11.pdf"))}
    assert list(results) == ["EOP", "ES01", "ET01", "CS", "MC03", "PR04"]
    assert all(r.reconciled and r.warnings == [] for r in results.values())
    assert len(results["EOP"].transactions) == 40
    # Prêt : chaque paiement est suivi de ses intérêts.
    pr = results["PR04"].transactions
    assert [t.payee == "Intérêts" for t in pr] == [False, True] * (len(pr) // 2)


def test_novembre_2026_identique_a_l_ofx():
    """Les 40 opérations du compte chèques ont la même date et le même montant que dans l'OFX."""
    import re

    text = private_file("compte-2026-11.ofx").read_text(encoding="latin-1")
    block = text.split("-EOP", 1)[1].split("</STMTRS>", 1)[0]
    ofx = Counter()
    for t in re.findall(r"<STMTTRN>(.*?)</STMTTRN>", block, re.S):
        d = re.search(r"<DTPOSTED>(\d{8})", t)[1]
        if d[4:6] == "11":
            ofx[(date(int(d[:4]), int(d[4:6]), int(d[6:])), Decimal(re.search(r"<TRNAMT>([-\d.]+)", t)[1]))] += 1
    eop = compte.read(private_file("compte-2026-11.pdf"))[0]
    assert Counter((t.date, t.amount) for t in eop.transactions) == ofx
