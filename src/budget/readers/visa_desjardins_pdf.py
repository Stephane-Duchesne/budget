"""Lecteur des relevés PDF de carte Visa Desjardins.

Port en Python de StatementToQif.ps1 : mêmes motifs, même règle de signe, même
déduction de l'année et même contrôle des totaux du sommaire.

Deux mises en page sont reconnues :
- l'ancienne (jusqu'au début de 2026) : dates « JJ MM », marchand et ville en
  colonnes séparées, taux BONIDOLLARS sur chaque achat ;
- la nouvelle (vue sur le relevé de novembre 2026) : dates « AAAA/MM/JJ »,
  marchand et ville dans une seule description, une section par carte, et deux
  lignes de plus pour un achat en devise étrangère.

Différences avec le script :
- le texte n'est pas obtenu par `pdftotext -layout` (programme externe) mais
  reconstruit à partir de la position des mots sur la page (pdfplumber) ;
- le marchand d'un achat par carte est découpé par position (25 caractères
  mesurés sur la page) et non par nombre de caractères dans le texte, ce qui
  évite d'y inclure la première lettre de la ville.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal
from pathlib import Path

import pdfplumber

from budget.models import Check, ReadResult, Transaction

FORMAT = "visa-desjardins-pdf"

# Ligne de transaction :
#   <jour> <mois> <jour inscr.> <mois inscr.> [<n° de référence>] <libellé> [<taux> %] <montant> [CR]
# Les deux paires de dates sont exigées, ce qui écarte les lignes d'en-tête
# du type « 26 02 2025 ... 2 069,52 » (échéance + nouveau solde).
TX_PATTERN = re.compile(
    r"^\s*(?P<d>\d{1,2})\s+(?P<m>\d{1,2})\s+"
    r"(?P<pd>\d{1,2})\s+(?P<pm>\d{1,2})\s+"
    r"(?:\d{6,}\s+)?"
    r"(?P<desc>.+?)\s+"
    r"(?P<rate>\d+(?:[.,]\d+)?\s*%\s+)?"
    r"(?P<amt>-?\d{1,3}(?:[  ]\d{3})*,\d{2})\s*(?P<cr>CR)?\s*$"
)

# « DATE DU RELEVÉ  Jour 06 Mois 01 Année 2026 »
STATEMENT_DATE_PATTERN = re.compile(
    r"DATE DU RELEV.\s+Jour\s+(?P<d>\d{1,2})\s+Mois\s+(?P<m>\d{1,2})\s+Ann.e\s+(?P<y>\d{4})"
)

# Lignes du « SOMMAIRE DES TRANSACTIONS COURANTES ». Les débits s'additionnent ;
# « Paiements / crédits » est le total des crédits.
SUMMARY_PATTERN = re.compile(
    r"^\s*(?P<label>Achats / d.bits|Avances d'argent|Frais de cr.dit|"
    r"Mensualit. financement Accord D|Paiements / cr.dits)\s+[+-]\s+"
    r"(?P<amt>\d{1,3}(?:[  ]\d{3})*,\d{2})(?=\s|$)"
)

# Une ligne qui commence comme une transaction mais ne correspond pas au motif
# est signalée, jamais ignorée en silence.
LOOKS_LIKE_TX = re.compile(r"^\s*\d{1,2}\s+\d{1,2}\s+\d{1,2}\s+\d{1,2}\s+\S")

# Largeur du champ « marchand » sur les achats par carte (Desjardins : 25 caractères).
PAYEE_WIDTH = 25

# Deux caractères dont le haut diffère de moins de cette valeur (en points) sont sur la même ligne.
LINE_TOLERANCE = 2.0


def parse_amount(text: str) -> Decimal:
    """« 1 234,56 » -> Decimal('1234.56')."""
    return Decimal(re.sub(r"[  ]", "", text).replace(",", "."))


class Word:
    """Un mot du relevé, avec ses caractères et sa position dans la ligne reconstruite."""
    __slots__ = ("text", "x0", "x1", "chars", "offset")

    def __init__(self, w: dict, offset: int):
        self.text = w["text"]
        self.x0 = w["x0"]
        self.x1 = w["x1"]
        self.chars = w["chars"]
        self.offset = offset


class Line:
    """Une ligne reconstruite : son texte et les mots qui la composent."""
    __slots__ = ("text", "words")

    def __init__(self, text: str, words: list[Word]):
        self.text = text
        self.words = words

    def word_at(self, offset: int) -> Word | None:
        return next((w for w in self.words if w.offset == offset), None)


def _char_width(c: dict) -> float:
    return max(c["x1"] - c["x0"], 0.1)


def page_lines(page) -> list[Line]:
    """Reconstruit les lignes d'une page à partir des mots et de leur position.

    L'écart entre deux mots est converti en nombre d'espaces selon la largeur des
    caractères voisins : sur les lignes en chasse fixe, on retrouve exactement les
    colonnes du relevé (comme pdftotext -layout) ; ailleurs, un grand écart donne
    au moins deux espaces, ce qui sépare les colonnes.
    """
    words = page.extract_words(return_chars=True, keep_blank_chars=False, use_text_flow=False)
    rows: list[tuple[float, list[dict]]] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        for top, row in rows:
            if abs(top - w["top"]) <= LINE_TOLERANCE:
                row.append(w)
                break
        else:
            rows.append((w["top"], [w]))

    lines = []
    for _, row in sorted(rows, key=lambda r: r[0]):
        row.sort(key=lambda w: w["x0"])
        text, placed = "", []
        for i, w in enumerate(row):
            if i:
                prev = row[i - 1]
                gap = w["x0"] - prev["x1"]
                width = _char_width(prev["chars"][-1])
                text += " " * max(1, round(gap / width))
            placed.append(Word(w, len(text)))
            text += w["text"]
        lines.append(Line(unicodedata.normalize("NFC", text), placed))
    return lines


def positional_payee(line: Line, desc_offset: int, desc_text: str) -> str:
    """Marchand = les PAYEE_WIDTH premiers caractères du libellé, mesurés sur la page.

    Le champ marchand des achats par carte a une largeur fixe ; la ville suit
    immédiatement. Le découpage par position évite d'avaler la première lettre de
    la ville quand le nom remplit tout le champ (« DEPANNEUR MOISE-VINCENT S »).
    """
    first = line.word_at(desc_offset)
    if first is None or not first.chars:
        return re.split(r"\s{2,}", desc_text)[0][:PAYEE_WIDTH]
    pitch = _char_width(first.chars[0])
    limit = first.x0 + PAYEE_WIDTH * pitch - pitch / 2
    parts, prev_x1 = [], None
    for w in line.words:
        if w.offset < desc_offset:
            continue
        if w.x0 >= limit:
            break
        # Un mot qui déborde du champ après un grand écart est la ville, décalée
        # d'un cran (ex. « TORBOX      TORBOX.APP ») : on s'arrête. Sans écart, c'est
        # un nom collé à la ville (« LA COCHONNE RICHAMBLY ») : on le coupe.
        crosses = w.x1 > limit + pitch / 2
        after_gap = prev_x1 is not None and w.x0 - prev_x1 >= 2.5 * pitch
        if crosses and after_gap:
            break
        parts.append("".join(c["text"] for c in w.chars if c["x0"] < limit))
        prev_x1 = w.x1
    return unicodedata.normalize("NFC", " ".join(p for p in parts if p))


def extract_lines(path: str | Path) -> list[Line]:
    with pdfplumber.open(path) as pdf:
        lines: list[Line] = []
        for page in pdf.pages:
            lines.extend(page_lines(page))
    return lines


def _resolve_year(ref: date, month: int, day: int, forced_year: int | None) -> date:
    """Les transactions précèdent la date du relevé : une date postérieure relève de l'année précédente."""
    if forced_year:
        return date(forced_year, month, day)
    d = date(ref.year, month, day)
    return d.replace(year=d.year - 1) if d > ref else d


def parse_lines(lines: list[Line], year: int | None = None) -> ReadResult:
    if any(NEW_TX_PATTERN.match(ln.text) for ln in lines):
        return parse_new_layout(lines)
    return parse_old_layout(lines, year)


def parse_old_layout(lines: list[Line], year: int | None = None) -> ReadResult:
    result = ReadResult(format=FORMAT)
    texts = [ln.text for ln in lines]

    m = STATEMENT_DATE_PATTERN.search("\n".join(texts))
    if m:
        ref = date(int(m["y"]), int(m["m"]), int(m["d"]))
        result.statement_date = ref
    elif year:
        ref = date(year, 12, 31)
    else:
        ref = date.today()
        result.warnings.append(
            "Date du relevé introuvable : on suppose que le relevé date des 12 derniers mois. "
            "Indiquez l'année si les dates sont fausses."
        )

    for ln in lines:
        line = ln.text
        t = TX_PATTERN.match(line)
        if not t:
            if LOOKS_LIKE_TX.match(line):
                result.warnings.append(f"Ligne ignorée (à vérifier) : {line.strip()}")
            continue
        try:
            tx_date = _resolve_year(ref, int(t["m"]), int(t["d"]), year)
            posted = _resolve_year(ref, int(t["pm"]), int(t["pd"]), year)
        except ValueError:
            result.warnings.append(f"Date impossible, ligne ignorée : {line.strip()}")
            continue

        amount = parse_amount(t["amt"])
        # Achat = dépense (négatif). CR ou signe moins = crédit (positif).
        is_credit = bool(t["cr"]) or amount < 0
        value = abs(amount) if is_credit else -amount

        raw_desc = t["desc"].strip()
        memo = re.sub(r"\s{2,}", " ", raw_desc)
        # Marchand = première colonne du libellé, pour que les marchands connus se retrouvent d'un relevé à l'autre.
        if t["rate"]:
            # Achat par carte : champ marchand de largeur fixe, suivi de la ville.
            payee = positional_payee(ln, t.start("desc"), raw_desc)
        else:
            payee = re.split(r"\s{2,}", raw_desc)[0]
        result.transactions.append(Transaction(
            date=tx_date, amount=value, payee=payee.strip(), memo=memo,
            posted_date=posted, raw=line.strip(),
        ))

    if not result.transactions:
        result.warnings.append("Aucune transaction trouvée : la mise en page du relevé a peut-être changé.")

    charges = -sum((t.amount for t in result.transactions if t.amount < 0), Decimal(0))
    credits = sum((t.amount for t in result.transactions if t.amount > 0), Decimal(0))
    expected_debits: Decimal | None = None
    expected_credits: Decimal | None = None
    for line in texts:
        s = SUMMARY_PATTERN.match(line)
        if not s:
            continue
        v = parse_amount(s["amt"])
        if s["label"].startswith("Paiements"):
            if expected_credits is None:
                expected_credits = v
        else:
            expected_debits = (expected_debits or Decimal(0)) + v
    result.checks = [
        Check("Achats / débits", charges, expected_debits),
        Check("Paiements / crédits", credits, expected_credits),
    ]
    return result


# --- Nouvelle mise en page (novembre 2026) -------------------------------------

AMOUNT = r"\d{1,3}(?:[  ]\d{3})*,\d{2}"

# 2026/10/06   2026/10/06   IGA EXTRA #8021 CHAMBLY QC   12,34
NEW_TX_PATTERN = re.compile(
    r"^\s*(?P<date>\d{4}/\d{2}/\d{2})\s+(?P<posted>\d{4}/\d{2}/\d{2})\s+"
    r"(?P<desc>.+?)\s+(?P<amt>-?" + AMOUNT + r")\s*(?P<cr>CR)?\s*$"
)
NEW_LOOKS_LIKE_TX = re.compile(r"^\s*\d{4}/\d{2}/\d{2}\s")

# « Transactions effectuées avec la carte de : NOM   XXXX XXXX XXXX 1111 » / « Opérations au compte   XXXX ... 1234 »
SECTION_PATTERN = re.compile(r"^\s*(?:(?P<card>Transactions effectu.es avec la carte)|Op.rations au compte).*?(?P<last4>\d{4})\s*$")
SECTION_TOTAL_PATTERN = re.compile(r"^\s*Total\s*:\s*(?P<amt>" + AMOUNT + r")\s*$")

# Achat en devise : une ligne « USD » puis « 5.75 X  1.40000000 ».
CURRENCY_PATTERN = re.compile(r"^\s*(?P<cur>[A-Z]{3})\s*$")
RATE_PATTERN = re.compile(r"^\s*(?P<amt>\d[\d,]*\.\d+)\s+X\s+(?P<rate>\d+\.\d+)\s*$")

NEW_STATEMENT_DATE_PATTERN = re.compile(
    r"Date du relev.\s+Jour\s+(?P<d>\d{1,2})\s+Mois\s+(?P<m>\d{1,2})\s+Ann.e\s+(?P<y>\d{4})"
)
ACCOUNT_NUMBER_PATTERN = re.compile(r"^\s*XXXX XXXX XXXX (?P<last4>\d{4})\s*$")

# Sommaire du compte. Le montant peut être sur la ligne suivante (« NOUVEAU SOLDE TOTAL » puis « = 123,45 »).
NEW_SUMMARY = {
    "previous": re.compile(r"SOLDE TOTAL PR.C.DENT\s+(?P<amt>-?" + AMOUNT + r")"),
    "payments": re.compile(r"^\s*PAIEMENTS\s+-\s+(?P<amt>" + AMOUNT + r")"),
    "credits": re.compile(r"^\s*CR.DITS\s+-\s+(?P<amt>" + AMOUNT + r")"),
    "purchases": re.compile(r"^\s*ACHATS / D.BITS\s+\+\s+(?P<amt>" + AMOUNT + r")"),
    "advances": re.compile(r"^\s*AVANCES D'ARGENT\s+\+\s+(?P<amt>" + AMOUNT + r")"),
    "fees": re.compile(r"^\s*FRAIS DE CR.DIT\s+\+\s+(?P<amt>" + AMOUNT + r")"),
    "new": re.compile(r"NOUVEAU SOLDE TOTAL\s*\n?\s*=\s*(?P<amt>-?" + AMOUNT + r")(?P<cr>\s*CR)?"),
}

# Ville et province à la fin de la description. Une ville tient en 13 caractères
# au plus (« SAINT-JEAN-SU ») ; ces premiers mots appartiennent à la ville qui suit.
PROVINCE_PATTERN = re.compile(r"\s+[A-Z]{2}$")
CITY_FIRST_WORDS = {
    "NORTH", "SOUTH", "EAST", "WEST", "NEW", "RICHMOND", "GREENFIELD", "SAINT", "SAINTE", "ST", "STE",
    "MONT", "POINTE", "VAL", "PORT", "BAIE", "CAP", "GRAND", "ILE", "NOTRE", "LAC", "SAN", "SANTA",
    "LOS", "LAS", "SALT", "NIAGARA", "THUNDER", "SAULT", "PRINCE", "TROIS", "DEUX", "PALO", "LONG",
}
CITY_MAX = 13


def split_merchant(desc: str, line: Line | None = None, desc_offset: int = 0) -> str:
    """Marchand sans la ville ni la province : « IGA EXTRA #8021 CHAMBLY QC » -> « IGA EXTRA #8021 ».

    Le relevé ne sépare plus les deux colonnes. On retire la province (deux lettres),
    puis la ville : ce qui suit un grand blanc s'il y en a un sur la page, sinon le
    dernier mot (avec le mot d'avant si c'est un début de nom de ville connu).
    """
    text = re.sub(r"\s+", " ", desc).strip()
    m = PROVINCE_PATTERN.search(text)
    if not m or " " not in text[:m.start()]:
        return text
    text = text[:m.start()]

    # Grand blanc entre deux mots (le champ marchand était complété par des espaces).
    if line is not None and line.words:
        words = [w for w in line.words if w.offset >= desc_offset]
        for a, b in zip(words, words[1:]):
            pitch = _char_width(a.chars[-1]) if a.chars else 2.0
            if b.x0 - a.x1 >= 4 * max(pitch, 2.0):
                head = re.sub(r"\s+", " ", line.text[desc_offset:b.offset]).strip()
                if head and len(head) < len(text):
                    return head
                break

    words = text.split(" ")
    city = [words.pop()]
    if len(words) > 1 and words[-1].upper() in CITY_FIRST_WORDS and len(words[-1]) + 1 + len(city[0]) <= CITY_MAX:
        city.insert(0, words.pop())
    return " ".join(words)


def parse_new_layout(lines: list[Line]) -> ReadResult:
    result = ReadResult(format=FORMAT)
    texts = [ln.text for ln in lines]
    joined = "\n".join(texts)

    m = NEW_STATEMENT_DATE_PATTERN.search(joined)
    if m:
        result.statement_date = date(int(m["y"]), int(m["m"]), int(m["d"]))
    for t in texts:
        a = ACCOUNT_NUMBER_PATTERN.match(t)
        if a:
            result.account_id = a["last4"]
            break

    card, on_card = None, False
    section_sums: dict[str, Decimal] = {}
    section_totals: dict[str, Decimal] = {}
    pending_currency = None
    for ln in lines:
        line = ln.text
        s = SECTION_PATTERN.match(line)
        if s:
            card = s["last4"]
            on_card = bool(s["card"])
            section_sums.setdefault(card, Decimal(0))
            continue
        tot = SECTION_TOTAL_PATTERN.match(line)
        if tot and card is not None:
            section_totals[card] = parse_amount(tot["amt"])
            continue
        c = CURRENCY_PATTERN.match(line)
        if c and result.transactions:
            pending_currency = c["cur"]
            continue
        r = RATE_PATTERN.match(line)
        if r and pending_currency and result.transactions:
            last = result.transactions[-1]
            note = f"{pending_currency} {r['amt']} × {r['rate']}"
            result.transactions[-1] = Transaction(
                date=last.date, amount=last.amount, payee=last.payee, memo=f"{last.memo} · {note}",
                posted_date=last.posted_date, raw=f"{last.raw} | {line.strip()}",
            )
            pending_currency = None
            continue
        pending_currency = None

        t = NEW_TX_PATTERN.match(line)
        if not t:
            if NEW_LOOKS_LIKE_TX.match(line):
                result.warnings.append(f"Ligne ignorée (à vérifier) : {line.strip()}")
            continue
        try:
            tx_date = date(*map(int, t["date"].split("/")))
            posted = date(*map(int, t["posted"].split("/")))
        except ValueError:
            result.warnings.append(f"Date impossible, ligne ignorée : {line.strip()}")
            continue
        amount = parse_amount(t["amt"])
        is_credit = bool(t["cr"]) or amount < 0
        value = abs(amount) if is_credit else -amount
        desc = re.sub(r"\s+", " ", t["desc"]).strip()
        payee = split_merchant(t["desc"], ln, t.start("desc"))
        memo = desc + (f" · carte {card}" if card and on_card else "")
        result.transactions.append(Transaction(
            date=tx_date, amount=value, payee=payee, memo=memo, posted_date=posted, raw=line.strip(),
        ))
        if card is not None:
            section_sums[card] += -value

    if not result.transactions:
        result.warnings.append("Aucune transaction trouvée : la mise en page du relevé a peut-être changé.")

    found = {}
    for key, pat in NEW_SUMMARY.items():
        m = pat.search(joined) if key in ("previous", "new") else next(
            (x for x in (pat.match(t) for t in texts) if x), None)
        if m:
            v = parse_amount(m["amt"])
            found[key] = -v if m.groupdict().get("cr") else v

    charges = -sum((t.amount for t in result.transactions if t.amount < 0), Decimal(0))
    credits = sum((t.amount for t in result.transactions if t.amount > 0), Decimal(0))
    debit_keys = ("purchases", "advances", "fees")
    credit_keys = ("payments", "credits")
    result.checks = [
        Check("Achats / débits", charges,
              sum((found[k] for k in debit_keys if k in found), Decimal(0)) if "purchases" in found else None),
        Check("Paiements / crédits", credits,
              sum((found[k] for k in credit_keys if k in found), Decimal(0)) if "payments" in found else None),
    ]
    for card_no, expected in section_totals.items():
        result.checks.append(Check(f"Total carte {card_no}", section_sums.get(card_no, Decimal(0)), expected))
    if "new" in found:
        # Solde d'une carte : dette en négatif dans l'application.
        result.closing_balance = -found["new"]
        if "previous" in found:
            result.checks.append(Check("Nouveau solde", found["previous"] + charges - credits, found["new"]))
    return result


def read(path: str | Path, year: int | None = None) -> ReadResult:
    """Lit un relevé PDF Visa Desjardins."""
    return parse_lines(extract_lines(path), year=year)


def sniff(path: str | Path) -> bool:
    """Vrai si le fichier ressemble à un relevé Visa Desjardins."""
    if Path(path).suffix.lower() != ".pdf":
        return False
    try:
        with pdfplumber.open(path) as pdf:
            first = (pdf.pages[0].extract_text() or "").upper()
            if "VISA" not in first or "TRANSACTIONS COURANTES" not in first:
                return False
            # La nouvelle mise en page n'écrit « Desjardins » que dans le logo (image) :
            # les BONIDOLLARS, programme propre à Desjardins, la trahissent.
            text = " ".join((p.extract_text() or "") for p in pdf.pages).upper()
    except Exception:
        return False
    return "DESJARDINS" in text or "BONIDOLLARS" in text
