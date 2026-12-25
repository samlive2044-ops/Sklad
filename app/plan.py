"""What already belongs to somebody: pieces in invoices Uzum has not taken yet, pieces on our shelf nobody holds."""
from __future__ import annotations

import json

from .core import Sklad
from .uzum import date_passed

WAITING = "status IN ('wait','making')"  # approved invoices that are not in Uzum yet


def _open(sklad: Sklad) -> list[dict]:
    """Invoices whose goods have not been written off our shelf, and approved ones waiting for a date."""
    rows = [r for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE canceled=0 AND doc_id IS NULL AND off IN (0,3) AND announced<>'old'")
            if not date_passed(r)]
    return rows + sklad.db.q(f"SELECT items, batch_id FROM auto_invoices WHERE {WAITING}")


def expected(sklad: Sklad, except_batch: int = 0) -> dict[int, int]:
    """sku -> pieces already in invoices Uzum has not accepted yet, or approved and waiting for a date."""
    out: dict[int, int] = {}
    for r in sklad.db.q("SELECT * FROM uzum_invoices WHERE done=0 AND canceled=0"):
        if date_passed(r) or (except_batch and r["batch_id"] == except_batch):
            continue  # its day went by and nothing came: it will not refill the stock
        for i in json.loads(r["items"] or "[]"):
            out[i["sku_id"]] = out.get(i["sku_id"], 0) + max(i["qty"] - i["accepted"], 0)
    for r in sklad.db.q(f"SELECT items, batch_id FROM auto_invoices WHERE {WAITING}"):
        if except_batch and r["batch_id"] == except_batch:
            continue
        for i in json.loads(r["items"]):
            out[i["sku_id"]] = out.get(i["sku_id"], 0) + i["qty"]
    return out


def promised(sklad: Sklad) -> dict[int, int]:
    """product -> pieces on our shelf that belong to an invoice. An invoice of a batch still on its way does not touch the shelf."""
    skus = {r["sku_id"]: r["product_id"] for r in sklad.db.q("SELECT sku_id, product_id FROM uzum_skus")}
    away = {r["id"] for r in sklad.db.q("SELECT id FROM docs WHERE type='supply' AND status IN ('planned','transit')")}
    out: dict[int, int] = {}
    for r in _open(sklad):
        if r["batch_id"] in away:
            continue
        for i in json.loads(r["items"] or "[]"):
            pid = skus.get(i["sku_id"])
            out[pid] = out.get(pid, 0) + i["qty"]
    return out


def on_shelf(sklad: Sklad) -> dict[int, int]:
    """product -> good pieces here that no planned shipment holds."""
    ours = {r["product_id"]: r["n"] for r in sklad.db.q(
        "SELECT product_id, COALESCE(SUM(qty),0) n FROM moves WHERE bucket='good' GROUP BY product_id")}
    held = {r["product_id"]: r["n"] for r in sklad.db.q(
        "SELECT l.product_id, SUM(l.qty) n FROM doc_lines l JOIN docs d ON d.id=l.doc_id "
        "WHERE d.type IN ('ship','transfer') AND d.status='planned' GROUP BY l.product_id")}
    return {pid: max(n - held.get(pid, 0), 0) for pid, n in ours.items()}


def free(sklad: Sklad) -> dict[int, int]:
    """product -> pieces on our shelf that no invoice has taken."""
    taken = promised(sklad)
    return {pid: max(n - taken.get(pid, 0), 0) for pid, n in on_shelf(sklad).items()}
