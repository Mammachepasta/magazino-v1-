import sqlite3
import math
import io
import os
from datetime import datetime, date
from flask import Flask, render_template, request, redirect, url_for, abort, jsonify, send_file

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

app = Flask(__name__)
DB = os.environ.get("DB_PATH", "gestionale.db")



# ---------------- DB ----------------
def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    c = conn()
    cur = c.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS prodotti (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        codice TEXT UNIQUE NOT NULL,
        nome TEXT NOT NULL,
        kg_per_confezione REAL NOT NULL CHECK (kg_per_confezione IN (1, 1.5, 2, 3))
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS clienti (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT UNIQUE NOT NULL
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS ordini (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER NOT NULL,
        data TEXT NOT NULL,              -- YYYY-MM-DD
        note TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (cliente_id) REFERENCES clienti(id)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS righe_ordine (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ordine_id INTEGER NOT NULL,
        prodotto_id INTEGER NOT NULL,
        kg REAL NOT NULL,
        confezioni INTEGER NOT NULL,
        kg_per_confezione REAL NOT NULL,
        FOREIGN KEY (ordine_id) REFERENCES ordini(id),
        FOREIGN KEY (prodotto_id) REFERENCES prodotti(id)
    )
    """)

    # movimenti: PRODUZIONE (+), ORDINE (-)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS movimenti (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data TEXT NOT NULL,              -- timestamp
        giorno TEXT NOT NULL,            -- YYYY-MM-DD (per filtri rapidi)
        tipo TEXT NOT NULL,              -- PRODUZIONE / ORDINE
        ref_id INTEGER,                  -- ordine_id se tipo=ORDINE, NULL se produzione
        prodotto_id INTEGER NOT NULL,
        kg_delta REAL NOT NULL,
        note TEXT,
        FOREIGN KEY (prodotto_id) REFERENCES prodotti(id)
    )
    """)

    c.commit()
    c.close()


# ---------------- UTILS ----------------
def ceil_conf(kg: float, kg_per_conf: float) -> int:
    if kg_per_conf <= 0:
        return 0
    return int(math.ceil(kg / kg_per_conf))


def get_giacenze():
    c = conn()
    cur = c.cursor()
    rows = cur.execute("""
        SELECT p.id, p.codice, p.nome, p.kg_per_confezione,
               COALESCE(SUM(m.kg_delta), 0) AS kg
        FROM prodotti p
        LEFT JOIN movimenti m ON m.prodotto_id = p.id
        GROUP BY p.id
        ORDER BY p.nome
    """).fetchall()
    c.close()

    out = []
    for r in rows:
        kg = float(r["kg"])
        conf = ceil_conf(kg, float(r["kg_per_confezione"]))
        out.append({
            "id": r["id"],
            "codice": r["codice"],
            "nome": r["nome"],
            "kg_per_confezione": float(r["kg_per_confezione"]),
            "kg": kg,
            "confezioni": conf
        })
    return out


def find_prodotto(cur, query: str):
    """
    Ricerca parziale per nome, oppure per codice.
    - Se query è tutta cifra (es. 1010), priorità al codice che inizia con query.
    - Altrimenti cerca nel nome.
    """
    q = query.strip()
    if not q:
        return []

    if q.isdigit():
        rows = cur.execute("""
            SELECT id, codice, nome, kg_per_confezione
            FROM prodotti
            WHERE codice LIKE ?
            ORDER BY codice
            LIMIT 20
        """, (q + "%",)).fetchall()
        if rows:
            return rows

    rows = cur.execute("""
        SELECT id, codice, nome, kg_per_confezione
        FROM prodotti
        WHERE lower(nome) LIKE lower(?)
           OR codice LIKE ?
        ORDER BY nome
        LIMIT 20
    """, ("%" + q + "%", q + "%")).fetchall()
    return rows


def get_prodotto_by_id(cur, prodotto_id: int):
    return cur.execute("""
        SELECT id, codice, nome, kg_per_confezione
        FROM prodotti
        WHERE id=?
    """, (prodotto_id,)).fetchone()


def delete_order(cur, ordine_id: int):
    cur.execute("DELETE FROM movimenti WHERE tipo='ORDINE' AND ref_id=?", (ordine_id,))
    cur.execute("DELETE FROM righe_ordine WHERE ordine_id=?", (ordine_id,))
    cur.execute("DELETE FROM ordini WHERE id=?", (ordine_id,))


# ---------------- API (autocomplete) ----------------
@app.route("/api/prodotti")
def api_prodotti():
    q = request.args.get("q", "")
    c = conn()
    cur = c.cursor()
    rows = find_prodotto(cur, q)
    c.close()
    return jsonify([{
        "id": r["id"],
        "codice": r["codice"],
        "nome": r["nome"],
        "kg_per_confezione": float(r["kg_per_confezione"])
    } for r in rows])


# ---------------- ROUTES ----------------
@app.route("/")
def home():
    return redirect(url_for("magazzino"))


# -------- MAGAZZINO / PRODOTTI --------
@app.route("/magazzino", methods=["GET", "POST"])
def magazzino():
    errore = None
    c = conn()
    cur = c.cursor()

    if request.method == "POST":
        try:
            codice = request.form["codice"].strip()
            nome = request.form["nome"].strip()
            kg_per_confezione = float(request.form["kg_per_confezione"])

            cur.execute("""
                INSERT INTO prodotti (codice, nome, kg_per_confezione)
                VALUES (?, ?, ?)
            """, (codice, nome, kg_per_confezione))

            c.commit()
            c.close()
            return redirect(url_for("magazzino"))
        except Exception as e:
            errore = str(e)

    # ultime azioni (movimenti)
    ultimi = cur.execute("""
        SELECT m.id, m.data, m.tipo, m.ref_id, p.codice, p.nome, m.kg_delta
        FROM movimenti m
        JOIN prodotti p ON p.id = m.prodotto_id
        ORDER BY m.id DESC
        LIMIT 10
    """).fetchall()

    c.close()
    return render_template("magazzino.html", righe=get_giacenze(), errore=errore, ultimi=ultimi)


@app.route("/prodotti/<int:prodotto_id>/delete", methods=["POST"])
def prodotto_delete(prodotto_id):
    c = conn()
    cur = c.cursor()

    usi = cur.execute("""
        SELECT
          (SELECT COUNT(*) FROM movimenti WHERE prodotto_id=?) +
          (SELECT COUNT(*) FROM righe_ordine WHERE prodotto_id=?)
        AS n
    """, (prodotto_id, prodotto_id)).fetchone()

    if int(usi["n"]) > 0:
        c.close()
        return "Impossibile cancellare: prodotto già usato in produzione/ordini.", 400

    cur.execute("DELETE FROM prodotti WHERE id=?", (prodotto_id,))
    c.commit()
    c.close()
    return redirect(url_for("magazzino"))


# -------- PRODUZIONE --------
@app.route("/produzione", methods=["GET", "POST"])
def produzione():
    errore = None
    c = conn()
    cur = c.cursor()

    today = date.today().strftime("%Y-%m-%d")

    if request.method == "POST":
        try:
            prodotto_id = int(request.form["prodotto_id"])
            kg = float(request.form["kg"])
            note = request.form.get("note", "").strip()

            p = get_prodotto_by_id(cur, prodotto_id)
            if not p:
                raise Exception("Prodotto non trovato")

            cur.execute("""
                INSERT INTO movimenti (data, giorno, tipo, ref_id, prodotto_id, kg_delta, note)
                VALUES (?, ?, 'PRODUZIONE', NULL, ?, ?, ?)
            """, (datetime.now().strftime("%Y-%m-%d %H:%M"), today, prodotto_id, kg, note))

            c.commit()
            c.close()
            return redirect(url_for("produzione"))
        except Exception as e:
            errore = str(e)

    prod_giorno = cur.execute("""
        SELECT m.id, m.data, p.codice, p.nome, p.kg_per_confezione, m.kg_delta, m.note
        FROM movimenti m
        JOIN prodotti p ON p.id = m.prodotto_id
        WHERE m.tipo='PRODUZIONE' AND m.giorno=?
        ORDER BY m.id DESC
    """, (today,)).fetchall()

    last_prod = cur.execute("""
        SELECT id FROM movimenti
        WHERE tipo='PRODUZIONE'
        ORDER BY id DESC LIMIT 1
    """).fetchone()

    c.close()
    return render_template("produzione.html", errore=errore, prod_giorno=prod_giorno, today=today, last_prod=last_prod)


@app.route("/produzione/undo", methods=["POST"])
def produzione_undo():
    c = conn()
    cur = c.cursor()
    last = cur.execute("""
        SELECT id FROM movimenti
        WHERE tipo='PRODUZIONE'
        ORDER BY id DESC LIMIT 1
    """).fetchone()
    if last:
        cur.execute("DELETE FROM movimenti WHERE id=?", (last["id"],))
        c.commit()
    c.close()
    return redirect(url_for("produzione"))


@app.route("/produzione/stampa")
def produzione_stampa():
    giorno = request.args.get("giorno", date.today().strftime("%Y-%m-%d"))
    c = conn()
    cur = c.cursor()

    rows = cur.execute("""
        SELECT m.data, p.codice, p.nome, p.kg_per_confezione, m.kg_delta, m.note
        FROM movimenti m
        JOIN prodotti p ON p.id = m.prodotto_id
        WHERE m.tipo='PRODUZIONE' AND m.giorno=?
        ORDER BY m.id ASC
    """, (giorno,)).fetchall()

    c.close()
    return render_template("produzione_stampa.html", rows=rows, giorno=giorno)


@app.route("/produzione/mov/<int:mov_id>/delete", methods=["POST"])
def produzione_mov_delete(mov_id):
    c = conn()
    cur = c.cursor()
    m = cur.execute("SELECT tipo FROM movimenti WHERE id=?", (mov_id,)).fetchone()
    if not m:
        c.close()
        abort(404)
    if m["tipo"] != "PRODUZIONE":
        c.close()
        return "Non consentito", 400

    cur.execute("DELETE FROM movimenti WHERE id=?", (mov_id,))
    c.commit()
    c.close()
    return redirect(url_for("produzione"))


# -------- ORDINI --------
@app.route("/ordini", methods=["GET", "POST"])
def ordini():
    errore = None
    c = conn()
    cur = c.cursor()

    today = date.today().strftime("%Y-%m-%d")

    if request.method == "POST":
        try:
            cliente_nome = request.form["cliente_nome"].strip()
            giorno = request.form["data"].strip()
            note = request.form.get("note", "").strip()

            if not cliente_nome:
                raise Exception("Inserisci nome cliente")

            # cliente create/lookup
            cur.execute("INSERT OR IGNORE INTO clienti (nome) VALUES (?)", (cliente_nome,))
            cliente = cur.execute("SELECT id FROM clienti WHERE nome=?", (cliente_nome,)).fetchone()
            cliente_id = int(cliente["id"])

            cur.execute("""
                INSERT INTO ordini (cliente_id, data, note, created_at)
                VALUES (?, ?, ?, ?)
            """, (cliente_id, giorno, note, datetime.now().strftime("%Y-%m-%d %H:%M")))
            ordine_id = cur.lastrowid

            inserted = 0

            for i in range(1, 13):
                pid = request.form.get(f"prodotto_id_{i}", "").strip()
                kg_s = request.form.get(f"kg_{i}", "").strip()

                if pid and kg_s:
                    prodotto_id = int(pid)
                    kg = float(kg_s)

                    p = get_prodotto_by_id(cur, prodotto_id)
                    if not p:
                        raise Exception(f"Prodotto non valido in riga {i}")

                    kg_per_conf = float(p["kg_per_confezione"])
                    confezioni = ceil_conf(kg, kg_per_conf)

                    cur.execute("""
                        INSERT INTO righe_ordine (ordine_id, prodotto_id, kg, confezioni, kg_per_confezione)
                        VALUES (?, ?, ?, ?, ?)
                    """, (ordine_id, prodotto_id, kg, confezioni, kg_per_conf))

                    cur.execute("""
                        INSERT INTO movimenti (data, giorno, tipo, ref_id, prodotto_id, kg_delta, note)
                        VALUES (?, ?, 'ORDINE', ?, ?, ?, ?)
                    """, (
                        datetime.now().strftime("%Y-%m-%d %H:%M"),
                        giorno,
                        ordine_id,
                        prodotto_id,
                        -kg,
                        f"Ordine {ordine_id} - {cliente_nome}"
                    ))

                    inserted += 1

            if inserted == 0:
                raise Exception("Ordine vuoto: inserisci almeno 1 riga prodotto + kg.")

            c.commit()
            c.close()

            # Salva e passa al successivo: resto su /ordini e svuoto form
            return redirect(url_for("ordini", saved=ordine_id))

        except Exception as e:
            errore = str(e)

    saved = request.args.get("saved")

    # ordini del giorno selezionato in alto (di default oggi)
    giorno_lista = request.args.get("giorno", today)

    ordini_giorno = cur.execute("""
        SELECT o.id, o.data, c.nome as cliente, o.note
        FROM ordini o
        JOIN clienti c ON c.id=o.cliente_id
        WHERE o.data=?
        ORDER BY o.id DESC
    """, (giorno_lista,)).fetchall()

    last_order = cur.execute("""
        SELECT id FROM ordini
        ORDER BY id DESC LIMIT 1
    """).fetchone()

    c.close()
    return render_template(
        "ordini.html",
        errore=errore,
        today=today,
        giorno_lista=giorno_lista,
        ordini_giorno=ordini_giorno,
        saved=saved,
        last_order=last_order
    )


@app.route("/ordini/<int:ordine_id>/stampa")
def ordine_stampa(ordine_id):
    c = conn()
    cur = c.cursor()

    o = cur.execute("""
        SELECT o.id, o.data, o.note, c.nome as cliente
        FROM ordini o
        JOIN clienti c ON c.id=o.cliente_id
        WHERE o.id=?
    """, (ordine_id,)).fetchone()
    if not o:
        c.close()
        abort(404)

    righe = cur.execute("""
        SELECT p.codice, p.nome, r.kg, r.confezioni
        FROM righe_ordine r
        JOIN prodotti p ON p.id=r.prodotto_id
        WHERE r.ordine_id=?
        ORDER BY p.nome
    """, (ordine_id,)).fetchall()

    tot_kg = sum(float(r["kg"]) for r in righe)
    tot_conf = sum(int(r["confezioni"]) for r in righe)

    c.close()
    return render_template("ordine_stampa.html", ordine=o, righe=righe, tot_kg=tot_kg, tot_conf=tot_conf)


@app.route("/ordini/<int:ordine_id>/delete", methods=["POST"])
def ordine_delete_route(ordine_id):
    c = conn()
    cur = c.cursor()
    delete_order(cur, ordine_id)
    c.commit()
    c.close()
    return redirect(url_for("ordini"))


@app.route("/ordini/undo", methods=["POST"])
def ordini_undo():
    # annulla ultimo ordine inserito
    c = conn()
    cur = c.cursor()
    last = cur.execute("SELECT id FROM ordini ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        delete_order(cur, int(last["id"]))
        c.commit()
    c.close()
    return redirect(url_for("ordini"))


# -------- PDF multi-ordini (selezionati) --------
@app.route("/ordini/pdf", methods=["POST"])
def ordini_pdf():
    ids = request.form.getlist("order_ids")
    if not ids:
        return "Seleziona almeno 1 ordine.", 400

    ordine_ids = [int(x) for x in ids]

    c = conn()
    cur = c.cursor()

    # recupero ordini in ordine crescente
    ords = cur.execute(f"""
        SELECT o.id, o.data, o.note, c.nome as cliente
        FROM ordini o
        JOIN clienti c ON c.id=o.cliente_id
        WHERE o.id IN ({",".join(["?"]*len(ordine_ids))})
        ORDER BY o.id ASC
    """, ordine_ids).fetchall()

    # PDF in memoria
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    y = height - 50
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawString(40, y, "Mamma che Pasta - Ordini selezionati")
    y -= 25
    pdf.setFont("Helvetica", 10)

    for o in ords:
        if y < 120:
            pdf.showPage()
            y = height - 50
            pdf.setFont("Helvetica", 10)

        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawString(40, y, f"Ordine #{o['id']}  |  Data: {o['data']}  |  Cliente: {o['cliente']}")
        y -= 14

        if o["note"]:
            pdf.setFont("Helvetica", 9)
            pdf.drawString(40, y, f"Note: {o['note']}")
            y -= 14

        righe = cur.execute("""
            SELECT p.codice, p.nome, r.kg, r.confezioni
            FROM righe_ordine r
            JOIN prodotti p ON p.id=r.prodotto_id
            WHERE r.ordine_id=?
            ORDER BY p.nome
        """, (o["id"],)).fetchall()

        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawString(40, y, "Codice")
        pdf.drawString(110, y, "Prodotto")
        pdf.drawString(370, y, "Kg")
        pdf.drawString(430, y, "Confezioni")
        y -= 12
        pdf.setFont("Helvetica", 9)

        tot_kg = 0.0
        tot_conf = 0
        for r in righe:
            if y < 90:
                pdf.showPage()
                y = height - 50
                pdf.setFont("Helvetica", 9)

            pdf.drawString(40, y, str(r["codice"]))
            pdf.drawString(110, y, str(r["nome"])[:38])
            pdf.drawRightString(405, y, f"{float(r['kg']):.2f}")
            pdf.drawRightString(500, y, str(int(r["confezioni"])))
            y -= 12
            tot_kg += float(r["kg"])
            tot_conf += int(r["confezioni"])

        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawString(40, y, f"Totale Kg: {tot_kg:.2f}   |   Totale Confezioni: {tot_conf}")
        y -= 20

    pdf.save()
    c.close()

    buffer.seek(0)
    filename = f"ordini_selezionati_{date.today().strftime('%Y%m%d')}.pdf"
    return send_file(buffer, as_attachment=True, download_name=filename, mimetype="application/pdf")


if __name__ == "__main__":
  init_db()

if __name__ == "__main__":
    app.run(debug=True)

