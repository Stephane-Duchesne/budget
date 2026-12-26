"""Virements entre deux comptes de l'utilisateur.

Un virement est une paire de transactions de montants opposés, dans deux
comptes, qui pointent l'une vers l'autre (transfer_id). Il n'a pas de catégorie
et ne compte ni comme dépense ni comme revenu.

- Liaison automatique : une transaction pas encore vérifiée est liée à la seule
  transaction d'un autre compte qui a le montant opposé, à quelques jours près,
  et seulement si celle-ci n'a, elle aussi, que cette contrepartie possible.
  Quand plusieurs transactions conviennent, on ne devine pas : l'utilisateur
  choisit dans l'écran de la transaction.
- Virement en attente : l'utilisateur indique le compte de l'autre côté avant
  que son relevé soit importé (transfer_account_id) ; la liaison se fait quand
  la contrepartie arrive. Vers un compte manuel, la contrepartie est créée.
- Tout lien se défait d'un clic : les deux côtés redeviennent à catégoriser.
"""
from __future__ import annotations

from datetime import date, timedelta

AUTO_DAYS = 3      # écart de dates toléré pour une liaison automatique
MANUAL_DAYS = 7    # écart proposé quand l'utilisateur choisit lui-même
CREATED = "virement-cree"   # marque (colonne raw) d'une contrepartie créée dans un compte manuel


def _tx(db, tx_id: int):
    return db.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()


def _window(t, days: int) -> tuple[str, str]:
    d = date.fromisoformat(t["date"])
    return (d - timedelta(days=days)).isoformat(), (d + timedelta(days=days)).isoformat()


def candidates(db, t, days: int = AUTO_DAYS, open_only: bool = True) -> list:
    """Contreparties possibles de `t` : autre compte, montant opposé, date proche, pas déjà liées.

    `open_only` : seulement des transactions pas encore vérifiées (ou en attente d'un virement
    depuis le compte de `t`), pour ne jamais toucher à l'historique ni aux choix déjà faits.
    """
    lo, hi = _window(t, days)
    sql = ("SELECT t.*, a.name AS account FROM transactions t JOIN accounts a ON a.id = t.account_id"
           " WHERE t.transfer_id IS NULL AND t.account_id != ? AND t.amount_cents = ? AND t.date BETWEEN ? AND ?")
    args: list = [t["account_id"], -t["amount_cents"], lo, hi]
    if t["transfer_account_id"]:
        sql += " AND t.account_id = ?"
        args.append(t["transfer_account_id"])
    if open_only:
        sql += (" AND ((t.status != 'confirmed' AND t.transfer_account_id IS NULL)"
                " OR t.transfer_account_id = ?)")
        args.append(t["account_id"])
    else:
        sql += " AND (t.transfer_account_id IS NULL OR t.transfer_account_id = ?)"
        args.append(t["account_id"])
    sql += " ORDER BY ABS(julianday(t.date) - julianday(?)), t.id"
    args.append(t["date"])
    return db.execute(sql, args).fetchall()


def _eligible(t) -> bool:
    return t["transfer_id"] is None and (t["status"] != "confirmed" or t["transfer_account_id"] is not None)


def link(db, a_id: int, b_id: int) -> None:
    """Lie deux transactions en virement : sans catégorie, confirmées."""
    with db:
        for x, y in ((a_id, b_id), (b_id, a_id)):
            db.execute("DELETE FROM splits WHERE transaction_id = ?", (x,))
            db.execute("UPDATE transactions SET transfer_id = ?, transfer_account_id = NULL, status = 'confirmed',"
                       " category_source = 'transfer' WHERE id = ?", (y, x))


def unlink(db, tx_id: int) -> None:
    """Défait un virement (ou un virement en attente) : les deux côtés redeviennent à catégoriser.

    Une contrepartie que l'application avait créée dans un compte manuel est supprimée.
    """
    t = _tx(db, tx_id)
    if t is None:
        return
    with db:
        for side in (t, _tx(db, t["transfer_id"]) if t["transfer_id"] else None):
            if side is None:
                continue
            if side["raw"] == CREATED and side["import_id"] is None:
                db.execute("DELETE FROM transactions WHERE id = ?", (side["id"],))
                continue
            db.execute("UPDATE transactions SET transfer_id = NULL, transfer_account_id = NULL,"
                       " status = 'to_categorize', category_source = NULL WHERE id = ?", (side["id"],))


def to_account(db, tx_id: int, account_id: int) -> str:
    """Virement avec un compte choisi par l'utilisateur.

    Renvoie 'linked' (contrepartie trouvée et liée), 'created' (compte manuel : contrepartie
    créée), 'pending' (en attente du relevé de l'autre compte) ou 'choose' (plusieurs
    contreparties possibles : à choisir dans la liste).
    """
    t = _tx(db, tx_id)
    acct = db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if t is None or acct is None or account_id == t["account_id"]:
        return "error"
    found = [c for c in candidates(db, t, MANUAL_DAYS, open_only=False) if c["account_id"] == account_id]
    if len(found) == 1:
        link(db, tx_id, found[0]["id"])
        return "linked"
    if len(found) > 1:
        return "choose"
    if acct["kind"] == "manual":
        with db:
            other = db.execute(
                "INSERT INTO transactions (account_id, date, amount_cents, payee, memo, label_clean, status, raw)"
                " VALUES (?,?,?,?,?,?, 'confirmed', ?)",
                (account_id, t["date"], -t["amount_cents"], t["payee"], t["memo"], t["label_clean"], CREATED),
            ).lastrowid
        link(db, tx_id, other)
        return "created"
    with db:
        db.execute("DELETE FROM splits WHERE transaction_id = ?", (tx_id,))
        db.execute("UPDATE transactions SET transfer_account_id = ?, status = 'confirmed',"
                   " category_source = 'transfer' WHERE id = ?", (account_id, tx_id))
    return "pending"


def auto_link(db, transaction_ids: list[int] | None = None) -> tuple[int, int]:
    """Lie les virements évidents. Renvoie (paires liées, transactions à plusieurs contreparties).

    Sans liste, parcourt toutes les transactions pas encore vérifiées : sert aussi aux
    relevés importés avant que la détection existe.
    """
    if transaction_ids is None:
        rows = db.execute("SELECT * FROM transactions WHERE transfer_id IS NULL AND"
                          " (status != 'confirmed' OR transfer_account_id IS NOT NULL) ORDER BY date, id").fetchall()
    else:
        if not transaction_ids:
            return 0, 0
        rows = db.execute(f"SELECT * FROM transactions WHERE id IN ({','.join('?' * len(transaction_ids))})"
                          " ORDER BY date, id", transaction_ids).fetchall()
    linked = ambiguous = 0
    for row in rows:
        t = _tx(db, row["id"])          # relue : elle a pu être liée entre-temps
        if t is None or not _eligible(t):
            continue
        found = candidates(db, t)
        if len(found) != 1:
            ambiguous += len(found) > 1
            continue
        other = _tx(db, found[0]["id"])
        back = candidates(db, other)
        if len(back) != 1 or back[0]["id"] != t["id"]:
            ambiguous += 1
            continue
        link(db, t["id"], other["id"])
        linked += 1
    return linked, ambiguous


def release_partners(db, transaction_ids: list[int]) -> None:
    """Avant de supprimer des transactions : leurs contreparties redeviennent à catégoriser."""
    if not transaction_ids:
        return
    marks = ",".join("?" * len(transaction_ids))
    db.execute(f"UPDATE transactions SET transfer_id = NULL, status = 'to_categorize', category_source = NULL"
               f" WHERE transfer_id IN ({marks}) AND id NOT IN ({marks})", transaction_ids + transaction_ids)
