"""Lecteur des relevés de compte PDF Desjardins (caisse).

Un relevé mensuel regroupe plusieurs comptes du même folio : compte chèques
(EOP), épargne (ES, ET, CS), marge de crédit (MC) et prêt (PR). Le lecteur
renvoie un résultat par compte.

Chaque montant est rangé dans sa colonne (Retrait, Dépôt, Intérêt, Avance…)
d'après sa position sous l'en-tête ; le solde affiché après chaque opération
sert ensuite de contrôle. Sur une marge ou un prêt, un remboursement devient
deux transactions : le paiement reçu et les intérêts, ce qui garde le solde
juste et permet de suivre les intérêts payés.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal
from pathlib import Path

import pdfplumber

from budget.models import Check, ReadResult, Transaction
from budget.readers.visa_desjardins_pdf import Line, extract_lines

FORMAT = "desjardins-compte-pdf"

MONTHS = {
    "JAN": 1, "FEV": 2, "MAR": 3, "AVR": 4, "MAI": 5, "JUN": 6, "JUIN": 6, "JUI": 7, "JUL": 7, "JUIL": 7,
    "AOU": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
MONTH_NAMES = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7,
    "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12,
}

# « 2 NOV PWW Paiement facture - AccèsD Internet / ... »
TX_START = re.compile(r"^\s*(?P<d>\d{1,2})\s+(?P<mon>[A-ZÉÛ]{3,4})\s+(?P<code>[A-Z]{2,4})\s+(?P<rest>\S.*)$")
# « EOP   COMPTE POUR PROFESSIONNELS », « MC 3   MARGE ATOUT », « CS    PART DE QUALIFICATION (B) »
ACCOUNT_LINE = re.compile(r"^\s*(?P<code>[A-Z]{2,3})(?: (?P<num>\d{1,2}))?\s{2,}(?P<name>[A-Za-zÀ-ÿ'].*?)\s*$")
OPENING = re.compile(r"^\s*Solde report.")
HEADER = re.compile(r"^\s*Date\s+Code\s+Description")
PERIOD = re.compile(
    r"du\s+(?P<d1>\d{1,2})(?:er)?\s+(?P<m1>[a-zéû]+)(?:\s+(?P<y1>\d{4}))?\s+au\s+"
    r"(?P<d2>\d{1,2})(?:er)?\s+(?P<m2>[a-zéû]+)\s+(?P<y2>\d{4})"
)
TRANSIT = re.compile(r"\b(?P<inst>\d{3})-(?P<transit>\d{5})-\d\b")
FOLIO = re.compile(r"^\s*(?P<folio>\d{4,7})\s+Page\s+\d+\s+de\s+\d+")
END = re.compile(r"^\s*SOMMAIRE DES FRAIS")

AMOUNT_WORD = re.compile(r"\d{1,3}\.\d{2}-?")
GROUP_WORD = re.compile(r"\d{1,3}")

# Dernier mot de chaque titre de colonne -> rôle du montant.
COLUMNS = {
    "Frais": "fee", "Retrait": "withdrawal", "Dépôt": "deposit", "Solde": "balance",
    "Intérêt": "interest", "Avance": "advance", "versé": "principal", "Remboursement": "repayment",
}
LOAN_CODES = {"MC", "PR"}


def _fold(text: str) -> str:
    t = unicodedata.normalize("NFKD", text)
    return "".join(c for c in t if not unicodedata.combining(c))


def parse_amount(text: str) -> Decimal:
    """« 1 234.56- » -> Decimal('-1234.56')."""
    neg = text.endswith("-")
    v = Decimal(re.sub(r"[\s-]", "", text))
    return -v if neg else v


def trailing_amounts(line: Line) -> tuple[list[tuple[Decimal, float]], int]:
    """Montants en fin de ligne, avec la position de leur bord droit.

    Renvoie aussi la position (dans le texte) où ils commencent. Un groupe de
    milliers (« 4 » dans « 1 234.56 ») est collé au mot qui suit.
    """
    words = line.words
    out: list[tuple[Decimal, float]] = []
    i = len(words) - 1
    start = len(line.text)
    while i >= 0 and AMOUNT_WORD.fullmatch(words[i].text):
        last = words[i]
        parts = [last.text]
        j = i - 1
        while (j >= 0 and GROUP_WORD.fullmatch(words[j].text) and re.match(r"\d{3}[.\s]", parts[0])
               and words[j + 1].x0 - words[j].x1 < 6):
            parts.insert(0, words[j].text)
            j -= 1
        out.insert(0, (parse_amount(" ".join(parts)), last.x1))
        start = words[j + 1].offset
        i = j
    return out, start


class _Account:
    def __init__(self, code: str, num: str | None, name: str):
        self.code, self.num, self.name = code, num, name
        self.opening: Decimal | None = None
        self.last_balance: Decimal | None = None
        self.loan = code in LOAN_CODES
        self.result = ReadResult(format=FORMAT)
        self.mismatch = False

    @property
    def key(self) -> str:
        return self.code + (f"{int(self.num):02d}" if self.num else "")

    @property
    def short(self) -> str:
        return f"{self.code} {self.num}" if self.num else self.code

    @property
    def label(self) -> str:
        """« Marge atout (MC 3) » : nom proposé pour un nouveau compte."""
        return f"{self.name[:1].upper()}{self.name[1:].lower()} ({self.short})"


def _year_for(month: int, end: date) -> int:
    return end.year - 1 if month > end.month else end.year


def parse_lines(lines: list[Line]) -> list[ReadResult]:
    texts = [ln.text for ln in lines]
    joined = "\n".join(texts)
    warnings: list[str] = []

    period_end = period_start = None
    m = PERIOD.search(_fold(joined).lower().replace("é", "e"))
    if m:
        y2 = int(m["y2"])
        m1, m2 = MONTH_NAMES.get(m["m1"]), MONTH_NAMES.get(m["m2"])
        if m1 and m2:
            period_end = date(y2, m2, int(m["d2"]))
            y1 = int(m["y1"]) if m["y1"] else (y2 - 1 if m1 > m2 else y2)
            period_start = date(y1, m1, int(m["d1"]))
    if period_end is None:
        period_end = date.today()
        warnings.append("Période du relevé introuvable : l'année des transactions est supposée.")

    prefix = ""
    t = TRANSIT.search(joined)
    f = next((FOLIO.match(x) for x in texts if FOLIO.match(x)), None)
    if t and f:
        prefix = f"{t['inst']}-{t['transit']}-{int(f['folio']):07d}-"

    accounts: dict[str, _Account] = {}
    current: _Account | None = None
    columns: list[tuple[float, str]] = []
    pending: dict | None = None     # opération dont les montants sont sur la ligne suivante

    def is_account_line(i: int) -> re.Match | None:
        a = ACCOUNT_LINE.match(texts[i])
        if not a:
            return None
        if "(SUITE)" in texts[i].upper():
            return a
        nxt = [x for x in texts[i + 1:i + 3]]
        return a if any(OPENING.match(x) or HEADER.match(x) for x in nxt) else None

    def record(acct: _Account, d: date, code: str, desc: str, amounts, raw: str):
        values: dict[str, Decimal] = {}
        for value, x1 in amounts:
            role = min(columns, key=lambda c: abs(c[0] - x1))[1] if columns else "balance"
            values[role] = values.get(role, Decimal(0)) + value
        desc = re.sub(r"\s+", " ", desc).strip()
        # « Remboursement automatique / de EOP: 100.00 $ » : le montant n'aide pas à reconnaître l'opération.
        payee = re.sub(r":?\s*[\d ]+\.\d{2}\s*\$$", "", desc).strip(" /")
        memo = f"{code} {desc}"
        r = acct.result
        txs: list[Transaction] = []

        def add(amount: Decimal, p: str = payee):
            txs.append(Transaction(date=d, amount=amount, payee=p, memo=memo, raw=raw,
                                   account=acct.key))

        bal = values.get("balance")
        if acct.loan:
            interest = values.get("interest", Decimal(0))
            advance = values.get("advance", Decimal(0))
            paid = values.get("principal", Decimal(0)) + values.get("repayment", Decimal(0))
            expected_delta = advance - paid
            prev = acct.last_balance if acct.last_balance is not None else acct.opening
            capitalized = (interest and bal is not None and prev is not None
                           and bal - prev == expected_delta + interest)
            if advance:
                add(-advance)
            if capitalized:
                if paid:
                    add(paid)
                add(-interest, "Intérêts")
            elif interest or paid:
                add(interest + paid)
                if interest:
                    add(-interest, "Intérêts")
        else:
            fee = values.get("fee", Decimal(0))
            main = values.get("deposit", Decimal(0)) - values.get("withdrawal", Decimal(0))
            if main:
                add(main)
            if fee:
                add(-fee, "Frais" if main else payee)
        if not txs and bal is None:
            r.warnings.append(f"Ligne sans montant reconnu : {raw}")
        r.transactions.extend(txs)

        if bal is not None:
            prev = acct.last_balance if acct.last_balance is not None else acct.opening
            if prev is not None and not acct.mismatch:
                change = sum((x.amount for x in txs), Decimal(0))
                computed = prev - change if acct.loan else prev + change
                if computed != bal:
                    acct.mismatch = True
                    r.warnings.append(
                        f"Solde différent du relevé après « {raw} » : calculé {computed}, relevé {bal}.")
            acct.last_balance = bal

    for i, ln in enumerate(lines):
        line = ln.text
        if END.match(line):
            break
        if HEADER.match(line):
            columns = []
            for w in ln.words:
                role = COLUMNS.get(w.text)
                if role:
                    columns.append((w.x1, role))
            continue
        a = is_account_line(i)
        if a:
            code, num = a["code"], a["num"]
            key = code + (f"{int(num):02d}" if num else "")
            if key not in accounts:
                accounts[key] = _Account(code, num, re.split(r"\s{2,}", a["name"])[0].replace("(SUITE)", "").strip())
            current = accounts[key]
            pending = None
            continue
        if current is None:
            continue
        if OPENING.match(line):
            amounts, _ = trailing_amounts(ln)
            if amounts:
                current.opening = amounts[-1][0]
            continue

        tx = TX_START.match(line)
        if tx:
            if pending:
                current.result.warnings.append(f"Ligne sans montant, ignorée : {pending['raw']}")
            mon = MONTHS.get(_fold(tx["mon"]))
            if mon is None:
                current.result.warnings.append(f"Mois inconnu, ligne ignorée : {line.strip()}")
                pending = None
                continue
            try:
                d = date(_year_for(mon, period_end), mon, int(tx["d"]))
            except ValueError:
                current.result.warnings.append(f"Date impossible, ligne ignorée : {line.strip()}")
                pending = None
                continue
            amounts, start = trailing_amounts(ln)
            desc = line[tx.start("rest"):start]
            if amounts:
                record(current, d, tx["code"], desc, amounts, line.strip())
                pending = None
            else:
                pending = {"d": d, "code": tx["code"], "desc": desc, "raw": line.strip()}
            continue

        if pending:
            amounts, start = trailing_amounts(ln)
            pending["desc"] += " " + line[:start]
            pending["raw"] += " " + line.strip()
            if amounts:
                record(current, pending["d"], pending["code"], pending["desc"], amounts, pending["raw"])
                pending = None

    results = []
    for acct in accounts.values():
        r = acct.result
        r.account_id = prefix + acct.key
        r.account_name = acct.label
        r.nature = "liability" if acct.loan else "asset"
        r.period_start, r.period_end, r.statement_date = period_start, period_end, period_end
        r.warnings = warnings + r.warnings
        sign = -1 if acct.loan else 1
        total = sum((x.amount for x in r.transactions), Decimal(0))
        if acct.opening is not None:
            r.opening_balance = sign * acct.opening
        closing = acct.last_balance if acct.last_balance is not None else acct.opening
        if closing is not None:
            r.closing_balance = sign * closing
        r.checks = [Check(
            f"{acct.short} : solde de fin",
            (r.opening_balance or Decimal(0)) + total,
            r.closing_balance if acct.opening is not None else None,
        )]
        results.append(r)
    if not results:
        results.append(ReadResult(format=FORMAT, warnings=warnings + [
            "Aucun compte trouvé : la mise en page du relevé a peut-être changé."]))
    return results


def read(path: str | Path) -> list[ReadResult]:
    """Lit un relevé de compte PDF Desjardins : un résultat par compte."""
    return parse_lines(extract_lines(path))


def sniff(path: str | Path) -> bool:
    """Vrai si le fichier ressemble à un relevé de compte de caisse Desjardins."""
    if Path(path).suffix.lower() != ".pdf":
        return False
    try:
        with pdfplumber.open(path) as pdf:
            first = pdf.pages[0].extract_text() or ""
    except Exception:
        return False
    up = first.upper()
    return "DESJARDINS" in up and "SOLDE REPORT" in up and "RELEVÉ DE COMPTE" in up
