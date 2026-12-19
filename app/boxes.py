"""Boxes on the shelves: where the goods stand. The quantity itself still comes only from `moves`.

Rule: what lies in boxes never exceeds the good balance of the warehouse. The rest is «без коробки».
"""
from __future__ import annotations

from . import core  # only used inside the methods: core imports this module

# the same letters typed on a Russian keyboard must not make a second shelf
LOOKALIKE = str.maketrans("АВЕКМНОРСТХ", "ABEKMHOPCTX")


def place_code(value) -> str:
    return "-".join(core.clean(value, 20).upper().translate(LOOKALIKE).replace("-", " ").split())


class Boxes:
    def boxed(self, pid: int, wid: int) -> int:
        return self.db.one("SELECT COALESCE(SUM(i.qty),0) n FROM box_items i JOIN boxes b ON b.id=i.box_id "
                           "WHERE i.product_id=? AND b.warehouse_id=?", pid, wid)["n"]

    def box_queue(self, pid: int, wid: int, first_doc: int = 0) -> list[dict]:
        """Boxes of the product, the one to open first on top: the oldest batch."""
        return self.db.q("SELECT b.id, b.place, b.received, i.qty FROM box_items i JOIN boxes b ON b.id=i.box_id "
                         "WHERE i.product_id=? AND b.warehouse_id=? AND i.qty>0 "
                         "ORDER BY (b.doc_id IS NOT NULL AND b.doc_id=?) DESC, b.received, b.id", pid, wid, first_doc)

    def _put(self, box_id: int, pid: int, qty: int, doc_id, user: dict):
        """qty > 0 goes into the box, qty < 0 comes out of it."""
        had = self.db.one("SELECT qty FROM box_items WHERE box_id=? AND product_id=?", box_id, pid)
        if had:
            self.db.run("UPDATE box_items SET qty=qty+? WHERE box_id=? AND product_id=?", qty, box_id, pid)
        else:
            self.db.run("INSERT INTO box_items(box_id,product_id,qty) VALUES(?,?,?)", box_id, pid, qty)
        self.db.run("INSERT INTO box_moves(box_id,product_id,doc_id,qty,user_id,at) VALUES(?,?,?,?,?,?)",
                    box_id, pid, doc_id, qty, user["id"], core.now())

    def _boxes_follow(self, doc_id: int, pid: int, wid: int, qty: int, user: dict):
        """Called after every change of the good balance."""
        if qty > 0:  # a cancelled or undone operation puts the pieces back where it took them from
            for r in self.db.q("SELECT m.box_id, SUM(m.qty) n FROM box_moves m JOIN boxes b ON b.id=m.box_id "
                               "WHERE m.doc_id=? AND m.product_id=? AND b.warehouse_id=? "
                               # a box recounted by hand since then is left as the person wrote it
                               "AND NOT EXISTS (SELECT 1 FROM box_moves c WHERE c.box_id=m.box_id "
                               "AND c.product_id=m.product_id AND c.doc_id IS NULL AND c.id>m.id) "
                               "GROUP BY m.box_id HAVING SUM(m.qty)<0", doc_id, pid, wid):
                back = min(qty, -r["n"])
                if back:
                    self._put(r["box_id"], pid, back, doc_id, user)
                    qty -= back
            return
        doc = self.db.one("SELECT type, warehouse_id FROM docs WHERE id=?", doc_id)
        # a shipment is packed from the boxes; a count or write-off only trims what no longer exists
        take = max(self.boxed(pid, wid) - self.balance(pid, wid), 0)
        # only the warehouse the goods leave from: undoing a transfer must not empty boxes where it arrived
        if doc and doc["type"] in ("ship", "transfer") and doc["warehouse_id"] == wid:
            take = max(take, -qty)
        elif doc and doc["type"] == "supply":  # an undone supply takes its own boxes with it
            own = self.db.one("SELECT COALESCE(SUM(i.qty),0) n FROM box_items i JOIN boxes b ON b.id=i.box_id "
                              "WHERE b.doc_id=? AND b.warehouse_id=? AND i.product_id=?", doc_id, wid, pid)["n"]
            take = max(take, min(own, -qty))
        for r in self.box_queue(pid, wid, first_doc=doc_id):
            if take <= 0:
                break
            got = min(take, r["qty"])
            self._put(r["id"], pid, -got, doc_id, user)
            take -= got

    def box(self, user: dict, box_id) -> dict:
        core.need(user, 1)
        b = self.db.one("SELECT b.id, b.warehouse_id, b.place, b.received, w.name warehouse FROM boxes b "
                        "JOIN warehouses w ON w.id=b.warehouse_id WHERE b.id=?",
                        core.as_int(box_id, "Номер коробки", 1))
        if not b:
            raise core.SkladError("Коробка не найдена")
        b["items"] = self.db.q("SELECT i.product_id, i.qty, p.name FROM box_items i JOIN products p "
                               "ON p.id=i.product_id WHERE i.box_id=? AND i.qty>0 ORDER BY p.name", b["id"])
        return b

    def boxes(self, user: dict, wid) -> dict:
        core.need(user, 1)
        wid = self.warehouse(wid)["id"]
        boxes = {}
        for r in self.db.q("SELECT b.id, b.place, b.received, i.product_id, i.qty, p.name FROM boxes b "
                           "JOIN box_items i ON i.box_id=b.id AND i.qty>0 JOIN products p ON p.id=i.product_id "
                           "WHERE b.warehouse_id=? ORDER BY b.place, b.id, p.name", wid):
            box = boxes.setdefault(r["id"], {"id": r["id"], "place": r["place"], "received": r["received"], "items": []})
            box["items"].append({"product_id": r["product_id"], "name": r["name"], "qty": r["qty"]})
        loose = self.db.q(
            "SELECT p.id product_id, p.name, m.n - COALESCE(x.n,0) qty FROM "
            "(SELECT product_id, SUM(qty) n FROM moves WHERE warehouse_id=? AND bucket='good' GROUP BY product_id) m "
            "JOIN products p ON p.id=m.product_id LEFT JOIN "
            "(SELECT i.product_id, SUM(i.qty) n FROM box_items i JOIN boxes b ON b.id=i.box_id WHERE b.warehouse_id=? "
            "GROUP BY i.product_id) x ON x.product_id=m.product_id "
            "WHERE p.archived=0 AND m.n - COALESCE(x.n,0) > 0 ORDER BY p.name", wid, wid)
        return {"boxes": list(boxes.values()), "loose": loose}

    def add_boxes(self, user: dict, data: dict) -> dict:
        """Puts pieces that already are on the books into one or several equal boxes."""
        core.need(user, 1)
        key = core.clean(data.get("client_key"), 60)
        with self.db.tx():
            if key:
                twins = self.db.q("SELECT id FROM boxes WHERE client_key=? ORDER BY id", key)
                if twins:
                    return {"ids": [t["id"] for t in twins]}
            wid = self.warehouse(data.get("warehouse_id"))["id"]
            pid = self.product(data.get("product_id"))["id"]
            qty = core.as_int(data.get("qty"), "Сколько штук в коробке", 1)
            copies = core.as_int(data.get("copies") or 1, "Сколько коробок", 1)
            if copies > 200:
                raise core.SkladError("Не больше 200 коробок за один раз")
            loose = self.balance(pid, wid) - self.boxed(pid, wid)
            if qty * copies > loose:
                raise core.SkladError(f"Без коробки только {max(loose, 0)} шт, а вы указали {qty * copies}")
            batch = self.db.one("SELECT d.id, d.updated_at FROM docs d JOIN doc_lines l ON l.doc_id=d.id "
                                "WHERE d.type='supply' AND d.status='received' AND d.warehouse_id=? AND l.product_id=? AND l.done_qty>0 "
                                "ORDER BY d.updated_at DESC, d.id DESC LIMIT 1", wid, pid)
            ids = []
            for _ in range(copies):
                box_id = self.db.run("INSERT INTO boxes(warehouse_id,place,doc_id,received,created_by,client_key) "
                                     "VALUES(?,?,?,?,?,?)", wid, place_code(data.get("place")),
                                     batch["id"] if batch else None, batch["updated_at"] if batch else core.now(),
                                     user["id"], key or None)
                self._put(box_id, pid, qty, None, user)
                ids.append(box_id)
            return {"ids": ids}

    def move_box(self, user: dict, box_id, place: str) -> dict:
        core.need(user, 1)
        with self.db.tx():
            box = self.box(user, box_id)
            self.db.run("UPDATE boxes SET place=? WHERE id=?", place_code(place), box["id"])
            return self.box(user, box["id"])

    def disband_box(self, user: dict, box_id) -> dict:
        """Cancels a box: its goods go back to «без коробки». Stock on the books does not change."""
        core.need(user, 2)
        with self.db.tx():
            box = self.box(user, box_id)
            for i in box["items"]:
                self._put(box["id"], i["product_id"], -i["qty"], None, user)
            return {"id": box["id"], "freed": sum(i["qty"] for i in box["items"])}

    def disband_many(self, user: dict, ids, writeoff: bool = False, reason: str = "") -> dict:
        """Several boxes at once (the tick marks of the screen). All or none: a wrong number cancels the whole.
        With writeoff the goods are also written off the stock: a normal «Списание» is made and waits for the owner,
        so the stock changes only after it is confirmed."""
        core.need(user, 2)
        ids = list(dict.fromkeys(ids or []))[:500]
        if not ids:
            raise core.SkladError("Не выбрано ни одной коробки")
        docs, freed = [], 0
        with self.db.tx():
            totals: dict[int, dict[int, int]] = {}  # warehouse -> product -> pieces
            for i in ids:
                box = self.box(user, i)
                for item in box["items"]:
                    per = totals.setdefault(box["warehouse_id"], {})
                    per[item["product_id"]] = per.get(item["product_id"], 0) + item["qty"]
                freed += self.disband_box(user, i)["freed"]
            if writeoff:
                why = core.clean(reason, 300) or "Товара в коробках нет в наличии"
                comment = f"Расформированы коробки №{', '.join(map(str, ids[:20]))}: {why}"
                for wid, per in totals.items():
                    if per:
                        docs.append(self.create_doc(user, {"type": "writeoff", "warehouse_id": wid, "comment": comment,
                                                           "lines": [{"product_id": p, "qty": q} for p, q in per.items()]})["id"])
        return {"boxes": len(ids), "freed": freed, "writeoffs": docs}

    def set_box_item(self, user: dict, box_id, pid, qty) -> dict:
        """Corrects what is written for a box (or adds a second product to it). Stock is not changed."""
        core.need(user, 2)
        with self.db.tx():
            box = self.box(user, box_id)
            pid = self.product(pid)["id"]
            qty = core.as_int(qty, "Количество", 0)
            was = next((i["qty"] for i in box["items"] if i["product_id"] == pid), 0)
            loose = self.balance(pid, box["warehouse_id"]) - self.boxed(pid, box["warehouse_id"])
            if qty - was > loose:
                raise core.SkladError(f"Без коробки только {max(loose, 0)} шт. Если товара больше, сделайте пересчёт")
            if qty != was:
                self._put(box["id"], pid, qty - was, None, user)
            return self.box(user, box["id"])

    def box_note(self, doc_id: int) -> str:
        """«Из коробок: №3 (A-1) 40 шт, №5 20 шт (коробок: 2)»: the boxes a shipment took its goods from."""
        rows = self.db.q("SELECT b.id, b.place, -SUM(m.qty) n FROM box_moves m JOIN boxes b ON b.id=m.box_id "
                         "WHERE m.doc_id=? GROUP BY b.id HAVING SUM(m.qty)<0 ORDER BY b.id", doc_id)
        if not rows:
            return ""
        shown = ", ".join(f"№{r['id']}" + (f" ({r['place']})" if r["place"] else "") + f" {r['n']} шт" for r in rows[:8])
        return f"Из коробок: {shown} (коробок: {len(rows)})"

    def pick(self, user: dict, doc_id) -> dict:
        """Which boxes to take for a planned shipment, or which ones were taken."""
        core.need(user, 1)
        d = self.doc(doc_id)
        planned = d["status"] == "planned"
        lines = []
        for line in d["lines"]:
            take, rest = [], line["qty"]
            if planned:
                for r in self.box_queue(line["product_id"], d["warehouse_id"]):
                    if rest <= 0:
                        break
                    got = min(rest, r["qty"])
                    take.append({"id": r["id"], "place": r["place"], "qty": got})
                    rest -= got
            else:
                take = self.db.q("SELECT b.id, b.place, -SUM(m.qty) qty FROM box_moves m JOIN boxes b ON b.id=m.box_id "
                                 "WHERE m.doc_id=? AND m.product_id=? GROUP BY b.id HAVING SUM(m.qty)<0 ORDER BY b.id",
                                 d["id"], line["product_id"])
                rest -= sum(t["qty"] for t in take)
            lines.append({"name": line["name"], "need": line["qty"], "take": take, "loose": max(rest, 0)})
        return {"planned": planned, "lines": lines}
