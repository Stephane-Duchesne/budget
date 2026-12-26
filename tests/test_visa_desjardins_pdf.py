from datetime import date
from decimal import Decimal

from budget.readers import qif, visa_desjardins_pdf as visa

from conftest import private_file

# Différences voulues avec StatementToQif.ps1 : le script coupait le marchand à
# 25 caractères de texte et y laissait la première lettre de la ville.
SCRIPT_PAYEE_FIXES = {
    "DEPANNEUR MOISE-VINCENT S": "DEPANNEUR MOISE-VINCENT",
    "BEN & FLORENTINE - 2781 C": "BEN & FLORENTINE - 2781",
    "ULTRAMAR SAINTE-EULALIE S": "ULTRAMAR SAINTE-EULALIE",
}


def test_janvier_2026_identique_au_script():
    result = visa.read(private_file("visa-2026-01.pdf"))
    expected = qif.read(private_file("visa-2026-01-script.qif")).transactions

    assert result.statement_date == date(2026, 1, 6)
    assert result.warnings == []
    assert result.reconciled
    assert [(c.label, c.expected) for c in result.checks] == [
        ("Achats / débits", Decimal("9332.20")),
        ("Paiements / crédits", Decimal("7185.59")),
    ]
    assert len(result.transactions) == len(expected) == 122
    for got, want in zip(result.transactions, expected):
        assert (got.date, got.amount, got.memo) == (want.date, want.amount, want.memo)
        assert got.payee == SCRIPT_PAYEE_FIXES.get(want.payee, want.payee)


def test_janvier_2026_details():
    txs = visa.read(private_file("visa-2026-01.pdf")).transactions
    by_payee = {t.payee: t for t in txs}
    # Crédit marqué CR -> montant positif
    assert by_payee["PAIEMENT CAISSE"].amount == Decimal("7000.00")
    # Achat de décembre sur un relevé de janvier -> année précédente
    assert txs[0].date == date(2025, 12, 3) and txs[0].posted_date == date(2025, 12, 4)
    # Accents conservés, nom collé à la ville coupé à la largeur du champ
    assert "PAIEMENT AUTORISÉ - PRÉLÈVEMENT EFFECTUÉ" in by_payee
    assert "WAL-MART SUPERCENTER#3140" in by_payee
    assert "RESTAURANT LA COCHONNE RI" in by_payee
    # Ville décalée d'un cran : pas dans le marchand
    assert "TORBOX" in by_payee


def test_lignes_synthetiques():
    lines = [visa.Line(t, []) for t in [
        "DATE DU RELEVÉ   Jour 05 Mois 02 Année 2025",
        "Achats / débits                +      30,00",
        "Paiements / crédits            -      10,00",
        "  28  01   29  01   CAFE DU COIN             MONTREAL     QC   1,00 %   30,00",
        "  30  01   30  01   PAIEMENT CAISSE                                     10,00CR",
        "  31  01   31  01   LIGNE MAL FORMEE",
    ]]
    r = visa.parse_lines(lines)
    assert [(t.date, t.amount) for t in r.transactions] == [
        (date(2025, 1, 28), Decimal("-30.00")),
        (date(2025, 1, 30), Decimal("10.00")),
    ]
    assert r.reconciled
    assert len(r.warnings) == 1 and "LIGNE MAL FORMEE" in r.warnings[0]


def test_totaux_qui_ne_concordent_pas():
    lines = [visa.Line(t, []) for t in [
        "DATE DU RELEVÉ   Jour 05 Mois 02 Année 2025",
        "Achats / débits                +      99,00",
        "Paiements / crédits            -       0,00",
        "  28  01   29  01   CAFE DU COIN             MONTREAL     QC   1,00 %   30,00",
    ]]
    r = visa.parse_lines(lines)
    assert not r.reconciled
    assert r.checks[0].computed == Decimal("30.00") and r.checks[0].expected == Decimal("99.00")


# --- Nouvelle mise en page (novembre 2026) ---

def new_layout_lines():
    return [visa.Line(t, []) for t in [
        "Date du relevé       Jour  04   Mois 11   Année 2026",
        "XXXX XXXX XXXX 1234",
        "SOLDE TOTAL PRÉCÉDENT                             10,00",
        "PAIEMENTS                                -                 50,00",
        "CRÉDITS                                  -                  5,00",
        "ACHATS / DÉBITS                           +             75,00",
        "AVANCES D'ARGENT                           +             0,00",
        "FRAIS DE CRÉDIT                              +             0,00",
        "NOUVEAU SOLDE TOTAL",
        "=         30,00",
        "Transactions effectuées avec la carte de : UNE PERSONNE        XXXX XXXX XXXX 1111",
        "2026/10/06       2026/10/06     IGA EXTRA #8021 CHAMBLY QC                 60,00",
        "2026/10/10       2026/10/12     NESPRESSO CANADA NORTH YORK ON             10,00",
        "Total :                                 70,00",
        "Transactions effectuées avec la carte de : AUTRE PERSONNE       XXXX XXXX XXXX 2222",
        "2026/10/18       2026/10/19     ANTHROPIC ANTHROPIC.COM CA                 5,00",
        "USD",
        "3.50 X  1.42857142",
        "Total :                                  5,00",
        "Opérations au compte                                            XXXX XXXX XXXX 1234",
        "2026/10/20       2026/10/21     AMZN Mktp CA     866-216-1072 ON           5,00CR",
        "2026/10/26       2026/10/26     PAIEMENT CAISSE - MERCI                   50,00CR",
    ]]


def test_nouvelle_mise_en_page_synthetique():
    r = visa.parse_lines(new_layout_lines())
    assert r.statement_date == date(2026, 11, 4) and r.account_id == "1234"
    assert r.warnings == [] and r.reconciled
    assert [c.label for c in r.checks] == [
        "Achats / débits", "Paiements / crédits", "Total carte 1111", "Total carte 2222", "Nouveau solde"]
    assert r.closing_balance == Decimal("-30.00")
    assert [(t.date, t.posted_date, t.amount, t.payee) for t in r.transactions] == [
        (date(2026, 10, 6), date(2026, 10, 6), Decimal("-60.00"), "IGA EXTRA #8021"),
        (date(2026, 10, 10), date(2026, 10, 12), Decimal("-10.00"), "NESPRESSO CANADA"),
        (date(2026, 10, 18), date(2026, 10, 19), Decimal("-5.00"), "ANTHROPIC"),
        (date(2026, 10, 20), date(2026, 10, 21), Decimal("5.00"), "AMZN Mktp CA"),
        (date(2026, 10, 26), date(2026, 10, 26), Decimal("50.00"), "PAIEMENT CAISSE - MERCI"),
    ]
    memos = [t.memo for t in r.transactions]
    assert memos[0] == "IGA EXTRA #8021 CHAMBLY QC · carte 1111"
    assert memos[2] == "ANTHROPIC ANTHROPIC.COM CA · carte 2222 · USD 3.50 × 1.42857142"
    assert memos[4] == "PAIEMENT CAISSE - MERCI"


def test_nouvelle_mise_en_page_total_de_carte_faux():
    lines = new_layout_lines()
    lines[13] = visa.Line("Total :                                 99,00", [])
    r = visa.parse_lines(lines)
    assert not r.reconciled
    bad = [c for c in r.checks if not c.ok]
    assert [(c.label, c.computed, c.expected) for c in bad] == [("Total carte 1111", Decimal("70.00"), Decimal("99.00"))]


def test_marchand_sans_ville():
    assert visa.split_merchant("SHDM - CDL MONTREAL QC") == "SHDM - CDL"
    assert visa.split_merchant("BAMBULAB CANADA LIMITE RICHMOND HILL ON") == "BAMBULAB CANADA LIMITE"
    assert visa.split_merchant("PAIEMENT CAISSE - MERCI") == "PAIEMENT CAISSE - MERCI"
    assert visa.split_merchant("FREDDI MONTREAL QC") == "FREDDI"


def test_novembre_2026():
    r = visa.read(private_file("visa-2026-11.pdf"))
    assert r.statement_date == date(2026, 11, 4)
    assert r.warnings == [] and r.reconciled
    assert len(r.transactions) == 48 + 61 + 3
    assert len([c for c in r.checks if c.label.startswith("Total carte")]) == 2
    assert sum(1 for t in r.transactions if "USD" in t.memo) == 3
