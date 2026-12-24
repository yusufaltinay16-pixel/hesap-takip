import os
import re
import json
import hashlib
from contextvars import ContextVar
from zoneinfo import ZoneInfo
import math
import csv
import socket
import secrets
from pathlib import Path
from datetime import datetime, date, timedelta
from collections import defaultdict
from statistics import median
from typing import Optional
from urllib.parse import quote, urlparse
from html import escape

import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, Form, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response
import uvicorn

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PORT = int(os.environ.get("PORT", "10000"))

app = FastAPI(title="Katlama Atölyesi Profesyonel Sistem")


@app.middleware("http")
async def disable_page_cache(request: Request, call_next):
    """Silinen veya güncellenen kayıtların telefonda eski haliyle kalmasını engeller."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

# Çalışan link sistemi:
# Her çalışan kendi tokenı ile kişiye özel link alır.
# Link formatı: https://katlama-sistem.onrender.com/w/<token>
LEGACY_WORKER_TOKENS = {}

DEFAULT_PUBLIC_BASE_URL = "https://katlama-sistem.onrender.com"


def public_base_url():
    """Çalışan linklerinde Render'in ozel 10.x adresinin kullanilmasini engeller."""
    value = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    invalid_values = ("http://10.", "https://10.", "http://127.", "https://127.",
                      "http://localhost", "https://localhost")
    if not value or value.lower().startswith(invalid_values):
        value = DEFAULT_PUBLIC_BASE_URL
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    return value.rstrip("/")


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def today():
    return datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d")


def this_month():
    return datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m")


def display_date(value):
    """Veritabanındaki YYYY-AA-GG tarihini ekranda GG.AA.YYYY gösterir."""
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except Exception:
        return str(value or "")


def normalize_date(value):
    """Kullanıcıdan gelen tarihleri veritabanında daima YYYY-AA-GG saklar."""
    raw = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise HTTPException(status_code=400, detail="Geçerli bir tarih girin: GG.AA.YYYY veya YYYY-AA-GG.")


def money(v):
    try:
        return f"{float(v or 0):,.2f} ₺".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "0,00 ₺"


def csv_money(value):
    """Türkçe Excel için para tutarlarını ondalık virgülle dışa aktarır."""
    return f"{num(value):.2f}".replace(".", ",")


def num(v):
    try:
        return float(v or 0)
    except Exception:
        return 0.0


def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL yok. Render > Environment kısmına Supabase DATABASE_URL ekle.")
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)


def rows(q, p=()):
    con=db()
    try:
        with con.cursor() as cur:
            cur.execute(q,p)
            return cur.fetchall()
    finally: con.close()


def one(q, p=()):
    con=db()
    try:
        with con.cursor() as cur:
            cur.execute(q,p)
            return cur.fetchone()
    finally: con.close()


def exec_db(q, p=()):
    con=db()
    try:
        with con.cursor() as cur:
            cur.execute("SELECT set_config('app.actor',%s,true)",(ACTOR.get(),))
            business_change = re.match(r"\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)",q,re.I)
            if business_change and business_change.group(1).lower() in BUSINESS_TABLES:
                # Tek kilit, eşzamanlı yazmalarda yedek/kayıt sınırını tutarlı tutar.
                cur.execute('SELECT pg_advisory_xact_lock(731946)')
                cur.execute("SELECT id FROM app_backups WHERE created_at>=date_trunc('day',now()) LIMIT 1")
                daily_missing = cur.fetchone() is None
                if daily_missing or q.lstrip().upper().startswith('DELETE'):
                    backup_in_transaction(cur,'Silme öncesi' if not daily_missing else 'Günlük otomatik yedek')
                cur.execute(q,p)
                result=cur.fetchone() if cur.description else None
                cur.execute('SELECT COUNT(*) n FROM audit_log')
                if cur.fetchone()['n'] % 20 == 0:
                    backup_in_transaction(cur,'20 işlem sonrası otomatik yedek')
            else:
                cur.execute(q,p)
                result=cur.fetchone() if cur.description else None
            con.commit()
            return next(iter(result.values())) if result else None
    except Exception:
        con.rollback(); raise
    finally:
        con.close()


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return "127.0.0.1"


def init_db():
    con = db(); c = con.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS workers(id SERIAL PRIMARY KEY,name TEXT NOT NULL UNIQUE,phone TEXT,token TEXT UNIQUE,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS firms(id SERIAL PRIMARY KEY,name TEXT NOT NULL UNIQUE,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS firm_receipts(
        id SERIAL PRIMARY KEY,firm_id INTEGER NOT NULL REFERENCES firms(id),
        receipt_date TEXT NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('payment','advance')),
        amount NUMERIC(18,2) NOT NULL CHECK(amount>0),note TEXT,created_at TEXT NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS firm_receipts_firm_date_idx ON firm_receipts(firm_id,receipt_date)")
    c.execute("""UPDATE firms SET name='TEMA KONFEKSİYON' WHERE name='Genel Firma'
                 AND NOT EXISTS(SELECT 1 FROM firms WHERE name='TEMA KONFEKSİYON')""")
    c.execute("""INSERT INTO firms(name,active,created_at) VALUES('TEMA KONFEKSİYON',1,%s) ON CONFLICT(name) DO UPDATE SET active=1""", (now_iso(),))
    c.execute("""CREATE TABLE IF NOT EXISTS products(id SERIAL PRIMARY KEY,name TEXT NOT NULL,firm_id INTEGER REFERENCES firms(id),firm_price DOUBLE PRECISION NOT NULL DEFAULT 0,worker_price DOUBLE PRECISION NOT NULL DEFAULT 0,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL)""")
    c.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS firm_id INTEGER REFERENCES firms(id)")
    c.execute("UPDATE products SET firm_id=(SELECT id FROM firms WHERE name='TEMA KONFEKSİYON') WHERE firm_id IS NULL")
    c.execute("ALTER TABLE products ALTER COLUMN firm_id SET NOT NULL")
    c.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS products_name_key")
    c.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='products_firm_name_key') THEN
            ALTER TABLE products ADD CONSTRAINT products_firm_name_key UNIQUE(firm_id,name);
        END IF;
    END $$""")
    c.execute("""UPDATE products p SET firm_id=(SELECT id FROM firms WHERE name='TEMA KONFEKSİYON')
                 WHERE p.firm_id IN (SELECT id FROM firms WHERE name='Genel Firma')
                 AND NOT EXISTS(
                    SELECT 1 FROM products x
                    WHERE x.firm_id=(SELECT id FROM firms WHERE name='TEMA KONFEKSİYON') AND x.name=p.name AND x.id<>p.id
                 )""")
    c.execute("""UPDATE firms SET active=0 WHERE name='Genel Firma'
                 AND NOT EXISTS(SELECT 1 FROM products WHERE firm_id=firms.id)""")
    c.execute("""CREATE TABLE IF NOT EXISTS work_types(id SERIAL PRIMARY KEY,product_id INTEGER NOT NULL REFERENCES products(id),name TEXT NOT NULL,worker_price DOUBLE PRECISION NOT NULL DEFAULT 0,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL,UNIQUE(product_id,name))""")
    c.execute("""CREATE TABLE IF NOT EXISTS entries(id SERIAL PRIMARY KEY,work_date TEXT NOT NULL,worker_id INTEGER NOT NULL REFERENCES workers(id),product_id INTEGER NOT NULL REFERENCES products(id),qty INTEGER NOT NULL,firm_price DOUBLE PRECISION NOT NULL,worker_price DOUBLE PRECISION NOT NULL,note TEXT,created_at TEXT NOT NULL,source TEXT DEFAULT 'telefon')""")
    c.execute("""CREATE TABLE IF NOT EXISTS payments(id SERIAL PRIMARY KEY,pay_date TEXT NOT NULL,worker_id INTEGER NOT NULL REFERENCES workers(id),amount DOUBLE PRECISION NOT NULL,note TEXT,created_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS advances(id SERIAL PRIMARY KEY,adv_date TEXT NOT NULL,worker_id INTEGER NOT NULL REFERENCES workers(id),amount DOUBLE PRECISION NOT NULL,note TEXT,created_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS expenses(id SERIAL PRIMARY KEY,exp_date TEXT NOT NULL,category TEXT NOT NULL,amount DOUBLE PRECISION NOT NULL,note TEXT,created_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS deliveries(id SERIAL PRIMARY KEY,deliv_date TEXT NOT NULL,worker_id INTEGER REFERENCES workers(id),product_id INTEGER NOT NULL REFERENCES products(id),firm_qty INTEGER NOT NULL DEFAULT 0,worker_qty INTEGER NOT NULL DEFAULT 0,note TEXT,created_at TEXT NOT NULL)""")
    c.execute("ALTER TABLE entries ADD COLUMN IF NOT EXISTS work_type_id INTEGER REFERENCES work_types(id)")
    c.execute("ALTER TABLE work_types ADD COLUMN IF NOT EXISTS pay_basis TEXT NOT NULL DEFAULT 'piece'")
    c.execute("ALTER TABLE work_types ADD COLUMN IF NOT EXISTS counts_product INTEGER NOT NULL DEFAULT 0")
    c.execute("""UPDATE work_types wt SET counts_product=1
                 WHERE LOWER(wt.name) LIKE '%katlama%'
                   AND wt.id=(SELECT MIN(x.id) FROM work_types x WHERE x.product_id=wt.product_id AND LOWER(x.name) LIKE '%katlama%')
                   AND NOT EXISTS(SELECT 1 FROM work_types y WHERE y.product_id=wt.product_id AND y.counts_product=1)""")
    c.execute("ALTER TABLE entries ADD COLUMN IF NOT EXISTS package_size INTEGER NOT NULL DEFAULT 1")
    # Eski kayıtlarda GG.AA.YYYY / GG/AA/YYYY olarak kalmış tarihler ay sonu
    # filtresine girmiyordu. Hepsini tek seferde standart biçime dönüştür.
    for table_name, column_name in (
        ("entries", "work_date"),
        ("deliveries", "deliv_date"),
        ("expenses", "exp_date"),
        ("payments", "pay_date"),
        ("advances", "adv_date"),
    ):
        c.execute(f"""UPDATE {table_name}
                      SET {column_name}=SUBSTRING({column_name},7,4)||'-'||SUBSTRING({column_name},4,2)||'-'||SUBSTRING({column_name},1,2)
                      WHERE {column_name} ~ '^[0-9]{{2}}[./-][0-9]{{2}}[./-][0-9]{{4}}$'""")
    default_firm = c.execute("SELECT id FROM firms WHERE name='TEMA KONFEKSİYON'")
    default_firm_id = c.fetchone()["id"]
    for name in ["Şal", "Eşarp", "Tekstil Ürün"]:
        c.execute("INSERT INTO products(name,firm_id,firm_price,worker_price,active,created_at) VALUES(%s,%s,0,0,1,%s) ON CONFLICT(firm_id,name) DO NOTHING", (name, default_firm_id, now_iso()))
    c.execute("SELECT id FROM workers WHERE token IS NULL OR token='' OR token='None'")
    for r in c.fetchall():
        c.execute("UPDATE workers SET token=%s WHERE id=%s", (secrets.token_urlsafe(14), r["id"]))

    # Mevcut tokenlar korunur; tokenı boş olan eski çalışanlara yukarıda otomatik kişiye özel link tokenı verilir.

    initialize_protection(c)
    merge_tema_receipt_duplicate(c)
    initialize_production_control(c)
    con.commit(); c.close(); con.close()


def merge_tema_receipt_duplicate(cur):
    """Tahsilatları teslim firmasına bağla; mükerrer boş firmayı arşivle."""
    cur.execute("SELECT value FROM app_settings WHERE key='tema_receipt_merge_v1'")
    if cur.fetchone():
        return
    cur.execute("SELECT id,name FROM firms WHERE id IN (1,2) ORDER BY id FOR UPDATE")
    firms = cur.fetchall()
    if [(r['id'],r['name']) for r in firms] != [(1,'TEMA KONFEKSİYON'),(2,'tema konfeksiyon')]:
        return
    cur.execute("""SELECT EXISTS(SELECT 1 FROM products WHERE firm_id=2)
        OR EXISTS(SELECT 1 FROM entries WHERE firm_id_snapshot=2)
        OR EXISTS(SELECT 1 FROM deliveries WHERE firm_id_snapshot=2) occupied""")
    if cur.fetchone()['occupied']:
        return
    backup_in_transaction(cur, 'Tema mükerrer firma tahsilatlarını birleştirme öncesi')
    cur.execute("SELECT set_config('app.actor','Tema mükerrer firma düzeltmesi',true)")
    cur.execute("UPDATE firm_receipts SET firm_id=1 WHERE firm_id=2")
    cur.execute("UPDATE firms SET active=0 WHERE id=2")
    cur.execute("INSERT INTO app_settings(key,value) VALUES('tema_receipt_merge_v1','1')")


BUSINESS_TABLES = ('firms','workers','products','work_types','entries','deliveries','payments','advances','expenses','firm_receipts')
ACTOR = ContextVar('actor', default='sistem')
CSRF = ContextVar('csrf', default='')
BOOTSTRAP_PASSWORD_HASH = 'pbkdf2_sha256$600000$f180e733c143a5c93b3ec7959c67dae2$b5f2477070e6f72991c1b213adfa8dbbc49114c3bf60ff583cbf355e038c5518'


def password_hash(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 600000).hex()
    return 'pbkdf2_sha256$600000$' + salt + '$' + digest


def password_matches(password, encoded):
    try:
        algorithm, iterations, salt, digest = encoded.split('$')
        if algorithm != 'pbkdf2_sha256' or len(password)>1024:
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), int(iterations)).hex()
        return secrets.compare_digest(actual, digest)
    except (ValueError, TypeError):
        return False


def session_key(value):
    return hashlib.sha256(value.encode()).hexdigest()


def backup_in_transaction(cur, reason):
    parts = []
    for table in BUSINESS_TABLES:
        parts.append("'%s', (SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY id),'[]'::jsonb) FROM %s t)" % (table, table))
    cur.execute('INSERT INTO app_backups(reason,payload) SELECT %s,jsonb_build_object(' + ','.join(parts) + ')', (reason,))
    cur.execute('DELETE FROM app_backups WHERE id NOT IN (SELECT id FROM app_backups ORDER BY id DESC LIMIT 30)')


def initialize_protection(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS admin_sessions(token_hash TEXT PRIMARY KEY,csrf TEXT NOT NULL,expires_at TIMESTAMPTZ NOT NULL);
        CREATE TABLE IF NOT EXISTS login_attempts(ip TEXT PRIMARY KEY,failures INTEGER NOT NULL DEFAULT 0,last_attempt TIMESTAMPTZ NOT NULL DEFAULT now());
        CREATE TABLE IF NOT EXISTS app_backups(id BIGSERIAL PRIMARY KEY,created_at TIMESTAMPTZ NOT NULL DEFAULT now(),reason TEXT NOT NULL,payload JSONB NOT NULL);
        CREATE TABLE IF NOT EXISTS audit_log(id BIGSERIAL PRIMARY KEY,table_name TEXT NOT NULL,operation TEXT NOT NULL,
          row_id INTEGER,actor TEXT NOT NULL,occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          before_data JSONB,after_data JSONB,restored_at TIMESTAMPTZ);
        CREATE INDEX IF NOT EXISTS audit_log_time_idx ON audit_log(occurred_at DESC);
    """)
    cur.execute("SELECT value FROM app_settings WHERE key='protection_v1'")
    first = cur.fetchone() is None
    if first:
        backup_in_transaction(cur, 'Güvenlik ve fiyat koruması öncesi')
    cur.execute("SELECT value FROM app_settings WHERE key='admin_password'")
    if not cur.fetchone():
        encoded = password_hash(os.environ['ADMIN_PASSWORD']) if os.environ.get('ADMIN_PASSWORD') else BOOTSTRAP_PASSWORD_HASH
        cur.execute("INSERT INTO app_settings(key,value) VALUES('admin_password',%s)", (encoded,))
    cur.execute('ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS firm_price NUMERIC(18,4)')
    cur.execute('ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS firm_id_snapshot INTEGER REFERENCES firms(id)')
    cur.execute('ALTER TABLE entries ADD COLUMN IF NOT EXISTS firm_id_snapshot INTEGER REFERENCES firms(id)')
    cur.execute('UPDATE deliveries d SET firm_price=p.firm_price FROM products p WHERE p.id=d.product_id AND d.firm_price IS NULL')
    cur.execute('UPDATE deliveries d SET firm_id_snapshot=p.firm_id FROM products p WHERE p.id=d.product_id AND d.firm_id_snapshot IS NULL')
    cur.execute('UPDATE entries e SET firm_id_snapshot=p.firm_id FROM products p WHERE p.id=e.product_id AND e.firm_id_snapshot IS NULL')
    cur.execute('ALTER TABLE deliveries ALTER COLUMN firm_price SET NOT NULL')
    cur.execute('ALTER TABLE deliveries ALTER COLUMN firm_id_snapshot SET NOT NULL')
    cur.execute('ALTER TABLE entries ALTER COLUMN firm_id_snapshot SET NOT NULL')
    # Authorized correction: October 2026 tulum work belongs to Tuzcuoglu.
    cur.execute("""SELECT EXISTS(SELECT 1 FROM entries WHERE product_id=77 AND firm_id_snapshot=24 AND work_date>='2026-10-01' AND work_date<'2026-11-01' AND EXISTS(SELECT 1 FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.id=77 AND p.name='tulum ütü' AND f.id=99 AND lower(f.name)='tuzcuoğlu bebe'))
        OR EXISTS(SELECT 1 FROM deliveries WHERE product_id=77 AND firm_id_snapshot=24 AND deliv_date>='2026-10-01' AND deliv_date<'2026-11-01' AND EXISTS(SELECT 1 FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.id=77 AND p.name='tulum ütü' AND f.id=99 AND lower(f.name)='tuzcuoğlu bebe')) needs_repair""")
    if cur.fetchone()["needs_repair"]:
        backup_in_transaction(cur, 'Ekim 2026 tulum ütü firma düzeltmesi öncesi')
    cur.execute("""CREATE OR REPLACE FUNCTION keep_record_prices() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF TG_TABLE_NAME='entries' THEN
          IF TG_OP='UPDATE' AND NEW.work_type_id IS NOT DISTINCT FROM OLD.work_type_id AND NEW.product_id=OLD.product_id THEN
            NEW.worker_price := OLD.worker_price; NEW.firm_price := OLD.firm_price;
            NEW.firm_id_snapshot := OLD.firm_id_snapshot;
          ELSIF TG_OP='UPDATE' OR NEW.firm_id_snapshot IS NULL THEN
            SELECT firm_id INTO NEW.firm_id_snapshot FROM products WHERE id=NEW.product_id;
          END IF;
        ELSE
          IF TG_OP='UPDATE' AND NEW.product_id=OLD.product_id THEN
            NEW.firm_price := OLD.firm_price; NEW.firm_id_snapshot := OLD.firm_id_snapshot;
          ELSE
            IF TG_OP='UPDATE' OR NEW.firm_price IS NULL THEN
              SELECT firm_price INTO NEW.firm_price FROM products WHERE id=NEW.product_id;
            END IF;
            IF TG_OP='UPDATE' OR NEW.firm_id_snapshot IS NULL THEN
              SELECT firm_id INTO NEW.firm_id_snapshot FROM products WHERE id=NEW.product_id;
            END IF;
          END IF;
        END IF;
        RETURN NEW;
      END $$;
      DROP TRIGGER IF EXISTS protect_entry_price ON entries;
      UPDATE entries SET firm_id_snapshot=99 WHERE product_id=77 AND firm_id_snapshot=24 AND work_date>='2026-10-01' AND work_date<'2026-11-01' AND EXISTS(SELECT 1 FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.id=77 AND p.name='tulum ütü' AND f.id=99 AND lower(f.name)='tuzcuoğlu bebe');
      CREATE TRIGGER protect_entry_price BEFORE INSERT OR UPDATE ON entries FOR EACH ROW EXECUTE FUNCTION keep_record_prices();
      DROP TRIGGER IF EXISTS protect_delivery_price ON deliveries;
      UPDATE deliveries SET firm_id_snapshot=99 WHERE product_id=77 AND firm_id_snapshot=24 AND deliv_date>='2026-10-01' AND deliv_date<'2026-11-01' AND EXISTS(SELECT 1 FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.id=77 AND p.name='tulum ütü' AND f.id=99 AND lower(f.name)='tuzcuoğlu bebe');
      CREATE TRIGGER protect_delivery_price BEFORE INSERT OR UPDATE ON deliveries FOR EACH ROW EXECUTE FUNCTION keep_record_prices();
      CREATE OR REPLACE FUNCTION remember_business_change() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE b JSONB; a JSONB;
      BEGIN
        IF TG_OP<>'INSERT' THEN b := to_jsonb(OLD); END IF;
        IF TG_OP<>'DELETE' THEN a := to_jsonb(NEW); END IF;
        IF TG_OP='UPDATE' AND a=b THEN RETURN NEW; END IF;
        INSERT INTO audit_log(table_name,operation,row_id,actor,before_data,after_data)
          VALUES(TG_TABLE_NAME,TG_OP,COALESCE((a->>'id')::int,(b->>'id')::int),
          COALESCE(NULLIF(current_setting('app.actor',true),''),'sistem'),b,a);
        IF TG_OP='DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
      END $$;
    """)
    for table in BUSINESS_TABLES:
        cur.execute(f'DROP TRIGGER IF EXISTS remember_change ON {table}')
        cur.execute(f'CREATE TRIGGER remember_change AFTER INSERT OR UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION remember_business_change()')
    if first:
        cur.execute("INSERT INTO app_settings(key,value) VALUES('protection_v1','1')")
    cur.execute('DELETE FROM admin_sessions WHERE expires_at<now()')


@app.middleware('http')
async def protect_access(request: Request, call_next):
    path = request.url.path
    month_value = request.query_params.get('m')
    if month_value:
        try:
            if not re.fullmatch(r'\d{4}-\d{2}',month_value): raise ValueError()
            datetime.strptime(month_value,'%Y-%m')
        except ValueError:
            return HTMLResponse('Ay biçimi YYYY-AA olmalı.',status_code=400)
    is_worker = path.startswith('/w/')
    public = path in ('/login','/health')
    session = None
    if not is_worker and not public:
        cookie = request.cookies.get('admin_session','')
        if cookie:
            session = one('SELECT csrf FROM admin_sessions WHERE token_hash=%s AND expires_at>now()', (session_key(cookie),))
        if not session:
            return RedirectResponse('/login', status_code=303, headers={'Cache-Control':'no-store'})
    csrf = session['csrf'] if session else request.cookies.get('form_csrf','')
    if not csrf:
        csrf = secrets.token_urlsafe(32)
    if request.method not in ('GET','HEAD','OPTIONS'):
        origin = request.headers.get('origin')
        if origin and urlparse(origin).netloc != request.url.netloc:
            return HTMLResponse('İşlem kaynağı doğrulanamadı.', status_code=403)
        await request.body()
        form = await request.form()
        supplied = str(form.get('csrf',''))
        expected = session['csrf'] if session else request.cookies.get('form_csrf','')
        if not expected or not secrets.compare_digest(supplied, expected):
            return HTMLResponse('Sayfa oturumu yenilenmeli. Sayfayı yenileyip tekrar deneyin.', status_code=403)
    actor = 'yönetici' if session else 'ziyaretçi'
    if is_worker:
        token = path.split('/')[2]
        worker = get_worker_by_token(token)
        actor = f"çalışan:{worker['id']}" if worker else 'geçersiz-link'
    actor_context = ACTOR.set(actor)
    csrf_context = CSRF.set(csrf)
    try:
        response = await call_next(request)
    finally:
        ACTOR.reset(actor_context); CSRF.reset(csrf_context)
    if not session and not request.cookies.get('form_csrf'):
        response.set_cookie('form_csrf', csrf, secure=True, httponly=True, samesite='strict', max_age=43200)
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    return response


@app.get('/health')
def health():
    return {'status':'ok'}


@app.get('/login', response_class=HTMLResponse)
def login_page(error: Optional[str] = None):
    msg = f"<p class='bad'>{escape(error)}</p>" if error else ''
    return page('Yönetici Girişi', f"<div class='card'>{msg}<form method='post' action='/login'><label>Yönetici şifresi</label><input type='password' name='password' required autocomplete='current-password'><br><button class='btn green'>Giriş Yap</button></form></div>", nav=False)


@app.post('/login')
def login(request: Request, password: str = Form(...)):
    ip = request.client.host if request.client else 'unknown'
    # Tek uygulama kilidi, eşzamanlı denemelerde hız sınırının aşılmasını önler.
    con=db()
    try:
        with con.cursor() as cur:
            cur.execute('SELECT pg_advisory_xact_lock(731945)')
            cur.execute("SELECT failures FROM login_attempts WHERE ip=%s AND last_attempt>now()-interval '15 minutes'", (ip,))
            attempts=cur.fetchone()
            if attempts and attempts['failures']>=8:
                return HTMLResponse('Çok fazla deneme. 15 dakika sonra tekrar deneyin.',status_code=429)
            cur.execute("SELECT value FROM app_settings WHERE key='admin_password'")
            config=cur.fetchone()
            if not config or not password_matches(password,config['value']):
                cur.execute("""INSERT INTO login_attempts(ip,failures) VALUES(%s,1)
                  ON CONFLICT(ip) DO UPDATE SET failures=CASE WHEN login_attempts.last_attempt>now()-interval '15 minutes' THEN login_attempts.failures+1 ELSE 1 END,last_attempt=now()""",(ip,))
                con.commit()
                return RedirectResponse('/login?error='+quote('Şifre hatalı.'),status_code=303)
            token=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(32)
            cur.execute("DELETE FROM login_attempts WHERE ip=%s",(ip,))
            cur.execute("INSERT INTO admin_sessions(token_hash,csrf,expires_at) VALUES(%s,%s,now()+interval '12 hours')",(session_key(token),csrf))
            con.commit()
        response=RedirectResponse('/dashboard',status_code=303)
        response.set_cookie('admin_session',token,max_age=43200,secure=True,httponly=True,samesite='strict')
        return response
    finally:
        con.close()


@app.post('/logout')
def logout(request: Request):
    exec_db('DELETE FROM admin_sessions WHERE token_hash=%s',(session_key(request.cookies.get('admin_session','')),))
    response=RedirectResponse('/login',status_code=303);response.delete_cookie('admin_session',secure=True,httponly=True,samesite='strict')
    return response


@app.get('/security', response_class=HTMLResponse)
def security_page(message: Optional[str] = None):
    logs=rows('SELECT * FROM audit_log ORDER BY id DESC LIMIT 200')
    trs=''
    labels={'INSERT':'Eklendi','UPDATE':'Değiştirildi','DELETE':'Silindi'}
    table_titles={'firms':'Firma','workers':'Çalışan','products':'Ürün','work_types':'İş Türü','entries':'Yapılan İş','deliveries':'Firma Teslimi','payments':'Çalışan Ödemesi','advances':'Çalışan Avansı','expenses':'Masraf','firm_receipts':'Firma Tahsilat / Avans'}
    field_titles={'qty':'Adet','firm_qty':'Teslim Adedi','work_date':'İş Tarihi','deliv_date':'Teslim Tarihi','pay_date':'Ödeme Tarihi','adv_date':'Avans Tarihi','receipt_date':'Tahsilat Tarihi','amount':'Tutar','worker_price':'Çalışan Birim Ücreti','firm_price':'Firma Birim Ücreti','note':'Açıklama','name':'Ad','active':'Aktif','package_size':'Paket İçi Adet','kind':'İşlem Türü'}
    for r in logs:
        before=r['before_data'] or {};after=r['after_data'] or {}
        changes={field_titles.get(k,k):{'önce':before.get(k),'sonra':after.get(k)} for k in set(before)|set(after) if before.get(k)!=after.get(k) and k!='token'}
        action=f"<form method='post' action='/history/{r['id']}/restore'><button class='btn green'>Silineni Geri Al</button></form>" if r['operation']=='DELETE' and not r['restored_at'] else ('Geri alındı' if r['restored_at'] else '')
        trs+=f"<tr><td>{escape(str(r['occurred_at']))}</td><td>{escape(r['actor'])}</td><td>{table_titles.get(r['table_name'],'Kayıt')} #{r['row_id']}</td><td>{labels.get(r['operation'],r['operation'])}</td><td><details><summary>Değişiklik</summary><pre style='white-space:pre-wrap'>{escape(json.dumps(changes,ensure_ascii=False,default=str))}</pre></details>{action}</td></tr>"
    backups=rows('SELECT id,created_at,reason FROM app_backups ORDER BY id DESC')
    backup_links=''.join(f"<p><a class='btn cyan' href='/backups/{r['id']}'>{escape(str(r['created_at']))} — {escape(r['reason'])}</a></p>" for r in backups)
    body=f"<div class='notice'>{escape(message)}</div>" if message else ''
    body+="<div class='card'><h2>Şifre Değiştir</h2><form method='post' action='/security/password'><label>Mevcut şifre</label><input type='password' name='current_password' required autocomplete='current-password'><label>Yeni şifre (en az 12 karakter)</label><input type='password' name='new_password' minlength='12' required autocomplete='new-password'><button class='btn green'>Şifreyi Değiştir</button></form></div>"
    body+=f"<div class='card'><h2>Yedekler</h2><p>Son 30 yedek tutulur. İndirdiğiniz yedeği bilgisayarınızda saklayın.</p><form method='post' action='/backups/create'><button class='btn green'>Şimdi Yedekle</button></form>{backup_links}</div><div class='card'><h2>İşlem Geçmişi (Son 200 İşlem)</h2><div class='table-wrap'><table><tr><th>TARİH</th><th>KİM</th><th>KAYIT</th><th>İŞLEM</th><th>AYRINTI / GERİ AL</th></tr>{trs}</table></div></div>"
    return page('Güvenlik, Yedek ve İşlem Geçmişi',body)


@app.post('/security/password')
def change_password(current_password: str=Form(...),new_password: str=Form(...)):
    current=one("SELECT value FROM app_settings WHERE key='admin_password'")
    if not current or not password_matches(current_password,current['value']) or not 12<=len(new_password)<=1024:
        return RedirectResponse('/security?message='+quote('Mevcut şifreyi ve yeni şifre uzunluğunu kontrol edin.'),status_code=303)
    con=db()
    try:
        with con.cursor() as cur:
            cur.execute("UPDATE app_settings SET value=%s WHERE key='admin_password'",(password_hash(new_password),))
            cur.execute('DELETE FROM admin_sessions')
        con.commit()
    finally: con.close()
    return RedirectResponse('/login?error='+quote('Şifre değişti. Yeni şifrenizle giriş yapın.'),status_code=303)


@app.post('/backups/create')
def backup_now():
    con=db()
    try:
        with con.cursor() as cur: backup_in_transaction(cur,'Elle alınan yedek')
        con.commit()
    finally: con.close()
    return RedirectResponse('/security?message='+quote('Yedek oluşturuldu.'),status_code=303)


@app.get('/backups/{bid}')
def download_backup(bid: int):
    backup=one('SELECT id,created_at,payload FROM app_backups WHERE id=%s',(bid,))
    if not backup: return HTMLResponse('Yedek bulunamadı.',status_code=404)
    return Response(json.dumps(backup,ensure_ascii=False,default=str),media_type='application/json',headers={'Content-Disposition':f'attachment; filename="katlama_yedek_{bid}.json"'})


@app.post('/history/{aid}/restore')
def restore_deleted(aid: int):
    con=db();message='Kayıt geri alındı. Hesaplar güncellendi.'
    try:
        with con.cursor() as cur:
            cur.execute("SELECT set_config('app.actor',%s,true)",(ACTOR.get(),))
            cur.execute("SELECT * FROM audit_log WHERE id=%s AND operation='DELETE' AND restored_at IS NULL FOR UPDATE",(aid,))
            log=cur.fetchone()
            if not log or log['table_name'] not in BUSINESS_TABLES:
                raise ValueError('Kayıt bulunamadı veya zaten geri alınmış.')
            table=log['table_name']
            cur.execute(f'SELECT id FROM {table} WHERE id=%s',(log['row_id'],))
            if cur.fetchone(): raise ValueError('Aynı numaralı kayıt var; üzerine yazılmadı.')
            backup_in_transaction(cur,'Geri alma öncesi')
            snapshot = dict(log['before_data'])
            if table == 'entries':
                snapshot.setdefault('approval_status','approved')
                snapshot.setdefault('approval_revision',0)
                snapshot.setdefault('approval_note','')
            cur.execute(f'INSERT INTO {table} SELECT * FROM jsonb_populate_record(NULL::{table},%s::jsonb)',(json.dumps(snapshot,default=str),))
            cur.execute('UPDATE audit_log SET restored_at=now() WHERE id=%s',(aid,))
        con.commit()
    except (ValueError, psycopg2.IntegrityError) as exc:
        con.rollback();message=str(exc) if isinstance(exc,ValueError) else 'Bağlı kayıt eksik veya çakışıyor. Önce ilgili firma/ürünü geri alın.'
    finally: con.close()
    return RedirectResponse('/security?message='+quote(message),status_code=303)




CSS = """
<style>
:root{--bg:#08111f;--card:#121a2d;--card2:#0f172a;--line:#25314a;--text:#f8fafc;--muted:#aab3c5;--green:#22c55e;--red:#ef4444;--blue:#1d4ed8;--yellow:#f59e0b;--purple:#8b5cf6;--cyan:#06b6d4}
*{box-sizing:border-box}body{margin:0;font-family:Arial,Segoe UI,sans-serif;background:linear-gradient(135deg,#06101f,#111827 60%,#08111f);color:var(--text)}.wrap{max-width:1320px;margin:0 auto;padding:14px 14px 90px}.top{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:12px}h1{font-size:24px;margin:8px 0}h2{margin:8px 0 14px}a{color:white;text-decoration:none}.nav{display:flex;gap:8px;flex-wrap:wrap}.nav a,.btn{background:var(--blue);border:0;color:white;padding:11px 14px;border-radius:12px;font-weight:800;cursor:pointer;display:inline-block;box-shadow:0 8px 18px #0003}.btn.green{background:var(--green);color:#06130b}.btn.red{background:var(--red)}.btn.gray{background:#334155}.btn.yellow{background:var(--yellow);color:#1b1100}.btn.purple{background:var(--purple)}.btn.cyan{background:var(--cyan);color:#031014}.card{background:rgba(18,26,45,.94);border:1px solid var(--line);border-radius:18px;padding:15px;margin:12px 0;box-shadow:0 14px 34px #0005}.grid{display:grid;grid-template-columns:repeat(5,1fr);gap:10px}label{font-size:13px;color:var(--muted);display:block;margin-bottom:5px;font-weight:700}input,select,textarea{width:100%;padding:13px;border-radius:12px;border:1px solid var(--line);background:#0f172a;color:white;font-size:16px}table{width:100%;border-collapse:separate;border-spacing:0;background:var(--card);border-radius:14px;overflow:hidden;table-layout:fixed}th,td{border-bottom:1px solid var(--line);padding:8px 7px;vertical-align:middle;white-space:normal;overflow:hidden;text-overflow:ellipsis;word-break:break-word;line-height:1.25}th{color:#cbd5e1;background:#111827;text-align:left;font-size:12px}td{font-size:12px}.table-wrap{overflow-x:auto;max-width:100%}.link-cell{max-width:260px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.link-cell a{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.actions{display:flex;gap:5px;flex-wrap:nowrap;align-items:center}.actions .btn{padding:8px 9px;border-radius:10px;font-size:12px;white-space:nowrap}form.inline{display:inline-block;margin:0}.workers-table th:nth-child(1),.workers-table td:nth-child(1){width:42px}.workers-table th:nth-child(2),.workers-table td:nth-child(2){width:120px}.workers-table th:nth-child(3),.workers-table td:nth-child(3){width:95px}.workers-table th:nth-child(4),.workers-table td:nth-child(4){width:65px}.workers-table th:nth-child(5),.workers-table td:nth-child(5),.workers-table th:nth-child(6),.workers-table td:nth-child(6),.workers-table th:nth-child(7),.workers-table td:nth-child(7),.workers-table th:nth-child(8),.workers-table td:nth-child(8){width:88px}.workers-table th:nth-child(9),.workers-table td:nth-child(9){width:260px}.workers-table th:nth-child(10),.workers-table td:nth-child(10){width:250px}.right{text-align:right}.center{text-align:center}.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:10px}.kpis.three{grid-template-columns:repeat(3,1fr)}.kpi{background:linear-gradient(180deg,#111827,#0f172a);border:1px solid var(--line);border-radius:16px;padding:15px;min-height:82px}.kpi b{font-size:24px;display:block;margin-top:6px}.kpi span{color:var(--muted);font-size:13px;font-weight:700}.notice{background:#052e1a;border:1px solid #166534;color:#dcfce7;padding:10px;border-radius:12px;margin:10px 0}.bad{background:#3b1111;border:1px solid #7f1d1d;color:#fee2e2;padding:10px;border-radius:12px;margin:10px 0}.copy{font-size:12px;word-break:break-all;color:#dbeafe}.small{font-size:12px;color:var(--muted)}.worker-hero{background:linear-gradient(135deg,#172554,#0f172a 55%,#052e1a);border:1px solid #334155;border-radius:24px;padding:18px;box-shadow:0 18px 45px #0008}.worker-title{font-size:28px;font-weight:900;margin:0 0 8px}.worker-sub{color:#cbd5e1;margin-bottom:12px}.worker-form input,.worker-form select{font-size:20px;padding:16px}.worker-form button{font-size:20px;padding:16px 22px;width:100%}.diff-plus{color:#22c55e;font-weight:900}.diff-minus{color:#ef4444;font-weight:900}.diff-zero{color:#cbd5e1;font-weight:900}.table-wrap{overflow:auto}.muted{color:#aab3c5}@media(max-width:900px){.grid,.kpis,.kpis.three{grid-template-columns:1fr}h1{font-size:20px}.nav a,.btn{width:100%;text-align:center}.worker-title{font-size:24px}.table-wrap{overflow:auto}}
table th.right,table td.right{text-align:center;font-variant-numeric:tabular-nums}
.nav a.delivery-link{background:var(--green);color:#06130b;box-shadow:0 8px 20px #22c55e55}
.diff-plus,.diff-minus{color:#ef4444}.diff-zero{color:#22c55e}
.record-list{display:grid;gap:12px}.record-card{background:#0f172a;border:1px solid var(--line);border-radius:16px;padding:14px}.record-head{display:flex;justify-content:space-between;gap:10px;align-items:flex-start;border-bottom:1px solid var(--line);padding-bottom:10px;margin-bottom:10px}.record-head b{font-size:18px}.record-date{color:var(--muted);font-size:14px;white-space:nowrap}.record-values{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}.record-value{background:#111827;border-radius:11px;padding:10px}.record-value span{display:block;color:var(--muted);font-size:12px;margin-bottom:5px}.record-value b{font-size:17px}.record-note{margin-top:10px;color:#cbd5e1}.record-actions{display:flex;gap:8px;margin-top:12px}.record-actions .btn,.record-actions form{flex:1}.record-actions button{width:100%}@media(max-width:600px){.record-values{grid-template-columns:1fr 1fr}.record-actions .btn{width:auto}.record-card{padding:12px}.record-head{display:block}.record-date{margin-top:5px}}
</style>
"""



MONEY_VISIBILITY = r"""<style>
.money-visibility{margin-left:auto}
html.hide-money input[name="firm_price"],html.hide-money.firm-amount-page input[name="amount"]{visibility:hidden}
</style>
<script>
(function(){
  const key = 'katlama-hide-firm-money';
  const title = document.title;
  const firmOnly = ['Firma Teslim','Firma Teslim Güncelle','Firma Tahsilat ve Avansları'].includes(title);
  document.documentElement.classList.toggle('firm-amount-page', firmOnly);
  const button = document.querySelector('.money-visibility');
  if (!button) return;
  const entries = [];
  const amount = /[−-]?\d[\d.,]*\s*(?:₺|TL\b)/g;
  const targets = new Set();
  function collect(root){
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (!node.parentElement.closest('script,style,textarea,.money-visibility')) targets.add(node);
    }
  }
  if (firmOnly) collect(document.querySelector('.wrap'));
  for (const table of document.querySelectorAll('table')) {
    const header = table.rows[0];
    if (!header) continue;
    const labels = Array.from(header.cells, c => c.textContent.trim().toLocaleUpperCase('tr-TR'));
    const firmAccount = table.classList.contains('firm-money-table') ||
      (labels[0] === 'FİRMA' && labels.includes('KALAN ALACAK / SONRAKİ AYA DEVİR')) ||
      (labels.includes('FİRMA') && labels.includes('TUTAR'));
    for (let col=0; col<labels.length; col++) {
      const label = labels[col];
      const firmColumn = firmAccount || label.includes('FİRMA HAKEDİŞ') ||
        label.includes('FİRMA HAK EDİŞ') || label.includes('FİRMADAN ALINAN') ||
        label.includes('BRÜT KÂR') || label.includes('SİZE KALAN') ||
        (title === 'Firma Aylık Raporu' && ['BİRİM TL','TOPLAM TL'].includes(label));
      if (firmColumn) for (const row of Array.from(table.rows).slice(1)) {
        if (row.cells[col]) collect(row.cells[col]);
      }
    }
  }
  for (const box of document.querySelectorAll('.firm-summary .kpi')) {
    if (!box.textContent.includes('İşçilik')) collect(box);
  }
  if (title === 'Katlama Atölyesi Ana Panel') {
    for (const box of document.querySelectorAll('.kpi')) {
      const label = box.querySelector('span');
      if (label && ['Tüm Firmalar Brüt Kâr','Masraflar Sonrası Net Kazanç'].includes(label.textContent.trim())) collect(box);
    }
  }
  if (title === 'Firma Aylık Raporu') {
    for (const box of document.querySelectorAll('.kpi')) {
      if (!box.textContent.includes('Çalışan Ücretleri')) collect(box);
    }
  }
  if (title === 'Firma / Ürün / Fiyat') {
    for (const option of document.querySelectorAll('option')) {
      if (option.textContent.includes('Firma fiyatı')) collect(option);
    }
  }
  for (const node of targets) {
    const original = node.nodeValue;
    const masked = original.replace(amount, '•••');
    if (original !== masked) entries.push([node, original, masked]);
  }
  let hidden = false;
  try { hidden = localStorage.getItem(key) === '1'; } catch (_) {}
  function update(){
    document.documentElement.classList.toggle('hide-money', hidden);
    for (const [node, original, masked] of entries) node.nodeValue = hidden ? masked : original;
    button.textContent = hidden ? 'Firma Tutarlarını Göster' : 'Firma Tutarlarını Gizle';
    button.setAttribute('aria-pressed', String(hidden));
  }
  button.addEventListener('click', function(){
    hidden = !hidden;
    try { localStorage.setItem(key, hidden ? '1' : '0'); } catch (_) {}
    update();
  });
  update();
})();
</script>"""


def page(title, body, nav=True):
    money_button = '<button type="button" class="btn gray money-visibility">Firma Tutarlarını Gizle</button>' if title in ("Katlama Atölyesi Ana Panel", "Firma / Ürün / Fiyat", "Firma Teslim", "Firma Teslim Güncelle", "Firma Tahsilat ve Avansları", "Firma Aylık Raporu", "Ay Sonu") else ""
    money_script = MONEY_VISIBILITY if money_button else ""
    nav_html = ""
    if nav:
        nav_html = """<div class="nav"><a href="/dashboard">Ana Panel</a><a class="delivery-link" href="/deliveries">Firmaya Gönderilen Adet</a><a href="/production-control">Üretim ve Çalışan Kontrolü</a><a href="/workers">Çalışan Linkleri</a><a href="/products">Firma / Ürün / Fiyat</a><a href="/expenses">Masraflar</a><a href="/payments">Ödemeler</a><a href="/firm-receipts">Firma Tahsilat / Avans</a><a href="/month">Ay Sonu</a><a href="/security">Güvenlik / Yedek / Geçmiş</a><form method="post" action="/logout"><button class="btn gray">Çıkış</button></form></div>"""
    if title == "Katlama Atölyesi Ana Panel":
        daily_section = re.search(r"<section[^>]*id='daily-work-totals'.*?</section>", body, flags=re.S)
        if daily_section:
            daily_html = daily_section.group(0)
            body = daily_html + nav_html + body[:daily_section.start()] + body[daily_section.end():]
        else:
            body = nav_html + body
    else:
        body = nav_html + body
    nav_html = ""
    body = re.sub(r"(<form\b[^>]*\bmethod\s*=\s*['\"]?post['\"]?[^>]*>)", lambda match: match.group(1)+"<input type='hidden' name='csrf' value='"+escape(CSRF.get())+"'>", body, flags=re.I)
    return f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)}</title>{CSS}</head><body><div class="wrap"><div class="top"><h1>{escape(title)}</h1>{money_button}{nav_html}</div>{body}</div>{money_script}<script>window.addEventListener("pageshow",function(e){{if(e.persisted)location.reload();}});</script></body></html>"""


@app.on_event("startup")
def startup():
    init_db()


@app.get("/", response_class=HTMLResponse)
def home():
    return RedirectResponse("/dashboard", status_code=303)


def calc_summary(month: Optional[str] = None):
    entry_where = "WHERE work_date LIKE %s" if month else ""
    deliv_where = "WHERE d.deliv_date LIKE %s" if month else ""
    exp_where = "WHERE exp_date LIKE %s" if month else ""
    p = (month + "%",) if month else ()

    firma = one(f"""SELECT COALESCE(SUM(d.firm_qty),0) qty,
                        COALESCE(SUM(d.firm_qty*d.firm_price),0) revenue
                 FROM deliveries d
                 JOIN products p ON p.id=d.product_id
                 {deliv_where}""", p)

    earned = one(f"SELECT COALESCE(SUM(qty*worker_price),0) total FROM approved_entries {entry_where}", p)
    production_where = "WHERE e.work_date LIKE %s" if month else ""
    production = one(f"""SELECT COALESCE(SUM(e.qty),0) qty FROM approved_entries e
                         JOIN work_types wt ON wt.id=e.work_type_id AND wt.counts_product=1
                         {production_where}""", p)
    exp = one(f"SELECT COALESCE(SUM(amount),0) total FROM expenses {exp_where}", p)
    advance_where = "WHERE adv_date LIKE %s" if month else ""
    payment_where = "WHERE pay_date LIKE %s" if month else ""
    advance_row = one(f"SELECT COALESCE(SUM(amount),0) total FROM advances {advance_where}", p)
    payment_row = one(f"SELECT COALESCE(SUM(amount),0) total FROM payments {payment_where}", p)

    hakedis = num(earned["total"] if earned else 0)
    advance = num(advance_row["total"] if advance_row else 0)
    paid = num(payment_row["total"] if payment_row else 0)
    labor = hakedis - advance - paid
    revenue = num(firma["revenue"] if firma else 0)
    expense = num(exp["total"] if exp else 0)

    return {
        "qty": num(firma["qty"] if firma else 0),
        "revenue": revenue,
        "worker_qty": num(production["qty"] if production else 0),
        "hakedis": hakedis,
        "advance": advance,
        "paid": paid,
        "labor": labor,
        "labor_remaining": labor,
        "expense": expense,
        "gross": revenue - hakedis,
        "net": revenue - hakedis - expense,
    }

def total_summary(): return calc_summary(None)
def month_summary(m): return calc_summary(m)


def diff_class(v):
    v = int(v or 0)
    return "diff-plus" if v > 0 else "diff-minus" if v < 0 else "diff-zero"


def last_entries(limit=300, month: Optional[str] = None):
    where = "WHERE e.work_date LIKE %s" if month else ""
    p = (month + "%", limit) if month else (limit,)
    return rows(f"""
    WITH ranked AS (
        SELECT e.*,ROW_NUMBER() OVER(PARTITION BY e.worker_id,e.work_date ORDER BY e.id) rn
        FROM approved_entries e {where}
    )
    SELECT e.id,e.work_date,w.name worker,COALESCE(wt.name,pr.name) product,e.qty,
           e.qty*e.worker_price hakedis,
           CASE WHEN e.rn=1 THEN COALESCE(ad.avans,0) ELSE 0 END avans,
           CASE WHEN e.rn=1 THEN COALESCE(pa.odeme,0) ELSE 0 END odeme,
           (e.qty*e.worker_price)
             - CASE WHEN e.rn=1 THEN COALESCE(ad.avans,0) ELSE 0 END
             - CASE WHEN e.rn=1 THEN COALESCE(pa.odeme,0) ELSE 0 END net_kalan,
           COALESCE(e.note,'') note
    FROM ranked e
    JOIN workers w ON w.id=e.worker_id
    JOIN products pr ON pr.id=e.product_id
    LEFT JOIN work_types wt ON wt.id=e.work_type_id
    LEFT JOIN (SELECT worker_id,adv_date,SUM(amount) avans FROM advances GROUP BY worker_id,adv_date) ad ON ad.worker_id=e.worker_id AND ad.adv_date=e.work_date
    LEFT JOIN (SELECT worker_id,pay_date,SUM(amount) odeme FROM payments GROUP BY worker_id,pay_date) pa ON pa.worker_id=e.worker_id AND pa.pay_date=e.work_date
    ORDER BY e.work_date DESC,e.id DESC LIMIT %s
    """, p)


def entries_table(data):
    trs = "".join([f"""<tr><td>{r['id']}</td><td>{display_date(r['work_date'])}</td><td>{escape(str(r['worker'] or ""))}</td><td class='right'>{int(num(r['qty']))}</td><td class='right'>{money(r['hakedis'])}</td><td class='right'>{money(r['avans'])}</td><td class='right'>{money(r['odeme'])}</td><td class='right'>{money(r['net_kalan'])}</td><td>{escape(str(r['note'] or ""))}</td><td><a class='btn yellow' href='/edit-entry/{r['id']}'>Güncelle</a> <form method='post' action='/delete-entry/{r['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>""" for r in data]) or "<tr><td colspan='10' class='center small'>Kayıt yok.</td></tr>"
    return f"""<div class='table-wrap'><table class='workers-table'><tr><th>ID</th><th>TARİH</th><th>ÇALIŞAN</th><th class='right'>ADET</th><th class='right'>HAKEDİŞ</th><th class='right'>AVANS</th><th class='right'>ÖDEME</th><th class='right'>NET KALAN</th><th>NOT</th><th>İŞLEM</th></tr>{trs}</table></div>"""


def dashboard_firm_cards(m, accounts, summaries):
    monthly = {r['firm_id']: r for r in summaries}
    cards = []
    for account in accounts:
        r = monthly.get(account['id'], {})
        metrics = [
            ('Firma Teslim Adet', str(int(num(r.get('delivered_qty'))))),
            ('Bu Ay Firma Hakedişi', money(account['earned'])),
            ('Bu Ay İşçilik Hakedişi', money(r.get('labor'))),
            ('Bu Ay Brüt Kâr', money(num(account['earned'])-num(r.get('labor')))),
            ('Önceki Aydan Alacak Devri', money(account['opening'])),
            ('Bu Ay Alınan Ödeme', money(account['collected'])),
            ('Bu Ay Alınan Avans', money(account['advance'])),
            ('Kalan Alacak / Sonraki Aya Devir', money(account['balance'])),
        ]
        boxes = ''.join(f"<div class='kpi'><span>{label}</span><b>{value}</b></div>" for label,value in metrics)
        cards.append(f"<section class='card firm-summary'><h2>{escape(account['firm_name'])}</h2><p class='small'>{escape(m)} dönemi</p><div class='kpis'>{boxes}</div><p><a class='btn cyan' href='/month/firms?m={m}&amp;firm_id={account['id']}'>Firma Aylık Raporu</a></p></section>")
    return ''.join(cards)


def dashboard_today_work(work_day=None, report_month=None):
    work_day = work_day or today()
    totals = rows("""
        SELECT COALESCE(wt.name, p.name) AS work_name,
               CASE WHEN wt.pay_basis='package' OR e.package_size>1 THEN 'paket' ELSE 'adet' END AS unit,
               SUM(e.qty) AS qty
        FROM approved_entries e
        JOIN products p ON p.id=e.product_id
        LEFT JOIN work_types wt ON wt.id=e.work_type_id
        WHERE e.work_date=%s
        GROUP BY 1,2
        ORDER BY 1,2
    """, (work_day,))
    delivery_total = one("SELECT COALESCE(SUM(firm_qty),0) AS qty FROM deliveries WHERE deliv_date=%s", (work_day,))
    delivery_qty = format(int(num(delivery_total['qty'])), ',').replace(',', '.')
    delivery_card = f"<div class='kpi'><span>Firma Teslim Adedi</span><b>{delivery_qty} adet</b></div>"
    cards = ''.join(
        f"<div class='kpi'><span>{escape(r['work_name'])}</span>"
        f"<b>{format(int(num(r['qty'])), ',').replace(',', '.')} {r['unit']}</b></div>"
        for r in totals
    )
    content = f"<div class='kpis'>{cards}</div>" if cards else "<div class='kpi'><span>Seçilen günde kayıt yok</span><b>0 adet</b><p>Başka bir tarih seçerek günlük toplamları görebilirsiniz.</p></div>"
    return (f"<section class='card' id='daily-work-totals' style='border:2px solid #22d3ee'>"
            f"<h2>Günlük Yapılan Toplam Adetler — {display_date(work_day)}</h2>"
            "<p>Onaylı işler burada iş türüne göre toplanır. <a class=\"btn cyan\" href=\"/production-control\">Tüm bildirimler ve onaylar</a></p>"
            "<form method='get' action='/dashboard' style='margin-bottom:18px'>"
            f"<input type='hidden' name='m' value='{escape(report_month or this_month())}'>"
            f"<label for='daily-work-date'>Gün seç</label><input id='daily-work-date' type='date' name='day' value='{work_day}' required style='max-width:200px;display:inline-block'> "
            "<button class='btn cyan' type='submit'>Günlük Toplamları Göster</button></form>"
            f"{delivery_card}{content}</section>")


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(m: Optional[str] = None, day: Optional[str] = None):
    m = m or this_month()
    try:
        work_day = datetime.strptime(day or today(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        work_day = today()
    sm = month_summary(m)
    worker_accounts = worker_month_summary_rows(m)
    worker_opening = sum(num(r['opening']) for r in worker_accounts)
    worker_balance = sum(num(r['balance']) for r in worker_accounts)
    firm_accounts = firm_account_summary(m)
    firm_opening = sum(num(r['opening']) for r in firm_accounts)
    firm_collected = sum(num(r["collected"]) for r in firm_accounts)
    firm_advance = sum(num(r["advance"]) for r in firm_accounts)
    firm_balance = sum(num(r["balance"]) for r in firm_accounts)
    firm_cards = dashboard_firm_cards(m, firm_accounts, firm_month_summary(m))
    compare = rows("""
    SELECT f.name firm_name,p.name product, COALESCE(fd.firm_qty,0) firm_qty,
           COALESCE(en.worker_qty,0) worker_qty,
           COALESCE(en.worker_qty,0)-COALESCE(fd.firm_qty,0) diff
    FROM products p
    JOIN firms f ON f.id=p.firm_id
    LEFT JOIN (SELECT product_id,SUM(firm_qty) firm_qty FROM deliveries WHERE deliv_date LIKE %s GROUP BY product_id) fd ON fd.product_id=p.id
    LEFT JOIN (SELECT e.product_id,SUM(e.qty) worker_qty FROM approved_entries e JOIN work_types wt ON wt.id=e.work_type_id WHERE wt.counts_product=1 AND e.work_date LIKE %s GROUP BY e.product_id) en ON en.product_id=p.id
    WHERE p.active=1 AND (COALESCE(fd.firm_qty,0)>0 OR COALESCE(en.worker_qty,0)>0)
    ORDER BY f.name,p.name
    """, (m+'%', m+'%'))
    comp = "".join([f"<tr><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td class='right'>{int(num(r['firm_qty']))}</td><td class='right'>{int(num(r['worker_qty']))}</td><td class='right {diff_class(r['diff'])}'>{int(num(r['diff']))}</td></tr>" for r in compare]) or "<tr><td colspan='5' class='center small'>Henüz kayıt yok.</td></tr>"
    stage_compare = rows("""
    SELECT f.name firm_name,p.name product,wt.name work_type,
           COALESCE(k.folded_qty,0) folded_qty,
           COALESCE(en.stage_qty,0) stage_qty,
           COALESCE(en.stage_qty,0)-COALESCE(k.folded_qty,0) diff
    FROM work_types wt
    JOIN products p ON p.id=wt.product_id
    JOIN firms f ON f.id=p.firm_id
    LEFT JOIN (
        SELECT e.product_id,SUM(e.qty) folded_qty
        FROM approved_entries e JOIN work_types x ON x.id=e.work_type_id
        WHERE x.counts_product=1 AND e.work_date LIKE %s GROUP BY e.product_id
    ) k ON k.product_id=p.id
    LEFT JOIN (
        SELECT e.work_type_id,SUM(e.qty*e.package_size) stage_qty
        FROM approved_entries e WHERE e.work_date LIKE %s GROUP BY e.work_type_id
    ) en ON en.work_type_id=wt.id
    WHERE p.active=1 AND wt.active=1 AND wt.counts_product=0
      AND (COALESCE(k.folded_qty,0)>0 OR COALESCE(en.stage_qty,0)>0)
    ORDER BY f.name,p.name,wt.name
    """, (m+'%', m+'%'))
    stage_trs = "".join([f"<tr><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td>{escape(str(r['work_type'] or ""))}</td><td class='right'>{int(num(r['folded_qty']))}</td><td class='right'>{int(num(r['stage_qty']))}</td><td class='right {diff_class(r['diff'])}'>{int(num(r['diff']))}</td><td class='{diff_class(r['diff'])}'>{'DOĞRU' if int(num(r['diff']))==0 else 'FAZLA' if num(r['diff'])>0 else 'EKSİK'}</td></tr>" for r in stage_compare]) or "<tr><td colspan='7' class='center small'>Kontrol edilecek işçilik kaydı yok.</td></tr>"
    body = f"""
    {dashboard_today_work(work_day, m)}
    <div class="card"><form method="get" action="/dashboard"><label for="dashboard-month">Ay seç</label><input id="dashboard-month" type="month" name="m" value="{m}" required style="max-width:200px;display:inline-block"> <button class="btn green">Göster</button> <a class="btn cyan" href="/month?m={m}">Ay Sonu Raporları</a></form><p class="small">Tüm adetler, gelirler, giderler ve hareketler seçilen aya aittir. Önceki aylardan kalan bakiyeler devir olarak gösterilir.</p></div>
    {firm_cards}
    <div class="card"><h2>Genel Aylık Sonuç</h2><div class="kpis three"><div class="kpi"><span>Genel Masraflar</span><b>{money(sm['expense'])}</b></div><div class="kpi"><span>Tüm Firmalar Brüt Kâr</span><b>{money(sm['gross'])}</b></div><div class="kpi"><span>Masraflar Sonrası Net Kazanç</span><b>{money(sm['net'])}</b></div></div><p class="small">Genel masraflar firmalara dağıtılmadan burada bir kez düşülür.</p></div>

    <div class="card"><h2>Çalışan Ödeme ve Borç Durumu</h2><div class="kpis"><div class="kpi"><span>Önceki Aydan Çalışan Borcu</span><b>{money(worker_opening)}</b></div><div class="kpi"><span>Bu Ay Hakediş</span><b>{money(sm['hakedis'])}</b></div><div class="kpi"><span>Bu Ay Ödeme</span><b>{money(sm['paid'])}</b></div><div class="kpi"><span>Bu Ay Avans</span><b>{money(sm['advance'])}</b></div><a class="kpi" href="/month/workers?m={m}"><span>Kalan Çalışan Borcu / Sonraki Aya Devir</span><b>{money(worker_balance)}</b></a></div><p class="small">Kalan borç = Önceki aydan devir + Bu ay hakediş − Bu ay ödeme − Bu ay avans.</p></div>
    {worker_account_table(worker_accounts)}
    {firm_account_table(firm_accounts)}
    <div class="card"><h2>Firma Teslimi ve Ana Ürün Adedi</h2><p class='small'>Her ürün için seçtiğiniz “Ana Adet” işi gerçek ürün adedi kabul edilir.</p><table><tr><th>Firma</th><th>Ürün</th><th class='right'>Firma Teslim Adet</th><th class='right'>Ana İş Adedi</th><th class='right'>Fark</th></tr>{comp}</table></div>
    <div class="card"><h2>İşçilik Adet Kontrolü</h2><p class='small'>Her işin adedi, o firma ve ürün için seçtiğiniz ana işin adediyle karşılaştırılır. Fark sıfırsa doğru, artıysa fazla, eksiyse eksik girilmiştir.</p><table><tr><th>Firma</th><th>Ürün</th><th>Yapılan İş</th><th class='right'>Ana İş Adedi</th><th class='right'>Girilen İş Adedi</th><th class='right'>Fark</th><th>Durum</th></tr>{stage_trs}</table></div>
    <div class="card"><h2>Son Çalışan Kayıtları</h2>{entries_table(last_entries(month=m))}</div>
    """
    return page("Katlama Atölyesi Ana Panel", body)


@app.get("/workers", response_class=HTMLResponse)
def workers(m: Optional[str] = None):
    try:
        report_month = datetime.strptime(m or this_month(), "%Y-%m").strftime("%Y-%m")
    except ValueError:
        report_month = this_month()
    host = public_base_url()
    accounts = {r['worker_id']: r for r in worker_month_summary_rows(report_month)}
    quantities = {r['worker_id']: r['qty'] for r in rows(
        "SELECT worker_id,SUM(qty) qty FROM approved_entries WHERE work_date LIKE %s GROUP BY worker_id", (report_month+'%',))}
    data = []
    for worker in rows("SELECT * FROM workers WHERE active=1 ORDER BY name"):
        account = accounts.get(worker['id'], {})
        data.append(dict(worker, qty=quantities.get(worker['id'],0),
            earned=account.get('earned',0), avans=account.get('advance',0),
            odeme=account.get('paid',0), opening=account.get('opening',0), net=account.get('balance',0)))
    trs = ""
    for w in data:
        legacy_token = None
        for old_token, old_name in LEGACY_WORKER_TOKENS.items():
            if str(w['name']).strip().lower().startswith(old_name.strip().lower()):
                legacy_token = old_token
                break
        kullanilan_token = legacy_token or w['token']
        path = f"/w/{kullanilan_token}?m={report_month}"
        link = host + path
        mesaj = f"Merhaba {escape(str(w['name'] or ""))} ……\n\nKatlama adet giriş linkin:\n{link}\n\nLinke tıkla, açılmazsa kopyalayıp Chrome'a yapıştır."
        wa = f"https://wa.me/?text={quote(mesaj)}"
        trs += f"<tr><td>{w['id']}</td><td>{escape(str(w['name'] or ""))}</td><td>{escape(str(w.get('phone') or ''))}</td><td class='right'>{int(num(w['qty']))}</td><td class='right'>{money(w['earned'])}</td><td class='right'>{money(w['opening'])}</td><td class='right'>{money(w['avans'])}</td><td class='right'>{money(w['odeme'])}</td><td class='right'>{money(w['net'])}</td><td class='link-cell'><a class='copy' href='{link}' target='_blank' title='{link}'>{link}</a></td><td><div class='actions'><a class='btn cyan' href='{link}' target='_blank'>Aç</a><a class='btn green' href='{wa}' target='_blank'>WhatsApp</a><form method='post' action='/refresh-worker-token/{w['id']}'><button class='btn yellow'>Yeni Link</button></form><form class='inline' method='post' action='/delete-worker/{w['id']}'><button class='btn red' type='submit'>Sil</button></form></div></td></tr>"
    body = f"""<style>
    .wrap{{max-width:none;width:100%;padding-left:12px;padding-right:12px}}
    .worker-wide-table{{table-layout:auto;min-width:1180px}}
    .worker-wide-table th,.worker-wide-table td{{width:auto!important;white-space:nowrap;word-break:normal;overflow:visible;font-size:12px;padding:10px 7px}}
    .worker-wide-table th{{white-space:normal;min-width:64px}}
    .worker-wide-table td:nth-child(2){{min-width:105px}}
    .worker-wide-table td:nth-child(3){{min-width:95px}}
    .worker-wide-table td:nth-child(10){{max-width:150px;width:150px!important;overflow:hidden}}
    .worker-wide-table td:nth-child(10) a{{max-width:150px;overflow:hidden;text-overflow:ellipsis}}
    .worker-wide-table td:last-child{{min-width:245px}}
    .worker-wide-table .actions{{display:flex;flex-wrap:wrap;gap:5px}}
    .worker-wide-table .actions form{{margin:0}}
    .worker-wide-table .actions .btn{{width:auto;padding:8px 9px;font-size:12px}}
    </style>
    <div class="card"><h2>Çalışan Ekle</h2><form method="post" action="/add-worker"><div class="grid"><div><label>Çalışan Adı</label><input name="name" required></div><div><label>Telefon</label><input name="phone" placeholder="05..."></div></div><br><button class="btn green">Çalışan Kaydet</button></form></div>
    <div class="card"><h2>Çalışan Linkleri — {report_month}</h2><form method="get"><label>Ay seç</label><input type="month" name="m" value="{report_month}" required><button class="btn cyan">Göster</button></form><div class='table-wrap'><table class='workers-table worker-wide-table'><tr><th>ID</th><th>ÇALIŞAN</th><th>TELEFON</th><th class='right'>ADET</th><th class='right'>BU AY HAKEDİŞ</th><th class='right'>ÖNCEKİ AYDAN DEVİR</th><th class='right'>BU AY AVANS</th><th class='right'>BU AY ÖDEME</th><th class='right'>NET KALAN</th><th>LİNK</th><th>İŞLEM</th></tr>{trs or '<tr><td colspan="11" class="center small">Çalışan yok.</td></tr>'}</table></div></div>
    """
    return page("Çalışan Linkleri", body)


@app.post("/add-worker")
def add_worker(name: str = Form(...), phone: str = Form("")):
    name = " ".join(name.strip().split())
    if name:
        exec_db("INSERT INTO workers(name,phone,token,active,created_at) VALUES(%s,%s,%s,1,%s) ON CONFLICT(name) DO UPDATE SET phone=EXCLUDED.phone, active=1, token=COALESCE(NULLIF(workers.token,''), EXCLUDED.token)", (name, phone, secrets.token_urlsafe(14), now_iso()))
    return RedirectResponse("/workers", status_code=303)


@app.post("/refresh-worker-token/{wid}")
def refresh_worker_token(wid: int):
    # Bu buton sadece seçilen çalışanın linkini yeniler. Diğer çalışanların linkleri değişmez.
    exec_db("UPDATE workers SET token=%s WHERE id=%s", (secrets.token_urlsafe(14), wid))
    return RedirectResponse("/workers", status_code=303)


@app.post("/delete-worker/{wid}")
def delete_worker(wid: int):
    exec_db("UPDATE workers SET active=0 WHERE id=%s", (wid,))
    return RedirectResponse("/workers", status_code=303)


@app.get("/products", response_class=HTMLResponse)
def products(error: Optional[str] = None):
    firms = rows("SELECT * FROM firms WHERE active=1 ORDER BY name")
    data = rows("""SELECT p.*,f.name firm_name FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.active=1 ORDER BY f.name,p.name""")
    deleted_products = rows("""SELECT p.id,p.name,f.name firm_name FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.active=0 ORDER BY f.name,p.name""")
    deleted_work_types = rows("""SELECT wt.id,wt.name,p.name product_name,f.name firm_name FROM work_types wt JOIN products p ON p.id=wt.product_id JOIN firms f ON f.id=p.firm_id WHERE wt.active=0 ORDER BY f.name,p.name,wt.name""")
    work_types = rows("""SELECT wt.*,p.name product_name,p.firm_price,f.name firm_name,
                        (SELECT COALESCE(SUM(x.worker_price),0) FROM work_types x WHERE x.product_id=wt.product_id AND x.active=1) total_labor
                        FROM work_types wt JOIN products p ON p.id=wt.product_id JOIN firms f ON f.id=p.firm_id
                        WHERE wt.active=1 AND p.active=1 ORDER BY f.name,p.name,wt.name""")
    profit_data = rows("""SELECT f.name firm_name,p.name product_name,p.firm_price,
                          COALESCE(SUM(CASE WHEN wt.pay_basis='piece' AND wt.active=1 THEN wt.worker_price ELSE 0 END),0) piece_labor,
                          COALESCE(SUM(CASE WHEN wt.pay_basis='package' AND wt.active=1 THEN wt.worker_price ELSE 0 END),0) package_labor
                          FROM products p JOIN firms f ON f.id=p.firm_id
                          LEFT JOIN work_types wt ON wt.product_id=p.id
                          WHERE p.active=1 GROUP BY f.name,p.id,p.name,p.firm_price ORDER BY f.name,p.name""")
    def product_row(p):
        move_opts = "".join([f"<option value='{f['id']}' {'selected' if f['id']==p['firm_id'] else ''}>{escape(str(f['name'] or ""))}</option>" for f in firms])
        return f"<tr><td>{p['id']}</td><td>{escape(str(p['firm_name'] or ""))}</td><td>{escape(str(p['name'] or ""))}</td><td class='right'>{money(p['firm_price'])}</td><td><form method='post' action='/move-product-firm/{p['id']}'><select name='firm_id'>{move_opts}</select><button class='btn yellow' type='submit'>Firmayı Değiştir</button></form><form method='post' action='/delete-product/{p['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>"
    trs = "".join([product_row(p) for p in data]) or "<tr><td colspan='5' class='center small'>Ürün yok.</td></tr>"
    wt_trs = "".join([f"<tr><td>{escape(str(w['firm_name'] or ""))}</td><td>{escape(str(w['product_name'] or ""))}</td><td>{escape(str(w['name'] or ""))}</td><td>{'ANA ADET' if w['counts_product']==1 else ('Paket başına işçilik' if w['pay_basis']=='package' else 'Adet başına işçilik')}</td><td class='right'>{money(w['worker_price'])}</td><td>{'<span class=\"diff-zero\">ANA ADET SEÇİLİ</span>' if w['counts_product']==1 else f'<form method=\"post\" action=\"/set-main-work/{w["id"]}\" style=\"display:inline\"><button class=\"btn green\" type=\"submit\">Ana Adet Yap</button></form>'} <form method='post' action='/delete-work-type/{w['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>" for w in work_types]) or "<tr><td colspan='6' class='center small'>Henüz işçilik aşaması yok.</td></tr>"
    opts = "".join([f"<option value='{p['id']}'>{escape(str(p['firm_name'] or ""))} — {escape(str(p['name'] or ""))} — Firma fiyatı {money(p['firm_price'])}</option>" for p in data])
    firm_opts = "".join([f"<option value='{f['id']}'>{escape(str(f['name'] or ""))}</option>" for f in firms])
    firm_trs = "".join([f"<tr><td>{f['id']}</td><td>{escape(str(f['name'] or ""))}</td></tr>" for f in firms])
    profit_trs = ""
    for p in profit_data:
        pack_sizes = (3,6,7) if num(p['package_labor']) > 0 else (1,)
        for pack_size in pack_sizes:
            labor_per_piece = num(p['piece_labor']) + (num(p['package_labor']) / pack_size if pack_size > 1 else 0)
            profit_per_piece = num(p['firm_price']) - labor_per_piece
            package_text = f"{pack_size}'lü paket" if pack_size > 1 else "Paket işi yok"
            profit_trs += f"<tr><td>{escape(str(p['firm_name'] or ""))}</td><td>{escape(str(p['product_name'] or ""))}</td><td>{package_text}</td><td class='right'>{money(p['firm_price'])}</td><td class='right'>{money(labor_per_piece)}</td><td class='right'>{money(profit_per_piece)}</td></tr>"
    if not profit_trs:
        profit_trs = "<tr><td colspan='6' class='center small'>Ürün veya işçilik kaydı yok.</td></tr>"
    deleted_product_trs = "".join([f"<tr><td>{escape(str(p['firm_name'] or ""))}</td><td>Ürün</td><td>{escape(str(p['name'] or ""))}</td><td><form method='post' action='/restore-product/{p['id']}'><button class='btn green'>Geri Getir</button></form></td></tr>" for p in deleted_products])
    deleted_work_trs = "".join([f"<tr><td>{escape(str(w['firm_name'] or ""))}</td><td>İşçilik</td><td>{escape(str(w['product_name'] or ""))} — {escape(str(w['name'] or ""))}</td><td><form method='post' action='/restore-work-type/{w['id']}'><button class='btn green'>Geri Getir</button></form></td></tr>" for w in deleted_work_types])
    deleted_trs = deleted_product_trs + deleted_work_trs or "<tr><td colspan='4' class='center small'>Geri getirilecek silinmiş kayıt yok.</td></tr>"
    error_box = f"<div class='bad'>{escape(str(error or ""))}</div>" if error else ""
    body = f"""{error_box}
    <div class="card"><h2>1. Firma Ekle</h2><form method="post" action="/save-firm"><div class="grid"><div><label>Firma Adı</label><input name="name" required></div></div><br><button class="btn green">Firmayı Kaydet</button></form><br><table><tr><th>ID</th><th>FİRMA</th></tr>{firm_trs}</table></div>
    <div class="card"><h2>2. Firmadan Alınan Ürün ve Fiyatı</h2><form method="post" action="/save-product"><div class="grid"><div><label>Firma</label><select name="firm_id" required>{firm_opts}</select></div><div><label>Ürün (örnek: Şal)</label><input name="name" required></div><div><label>Firmadan Alınan Birim Fiyat</label><input name="firm_price" type="number" step="0.01" min="0" required></div></div><br><button class="btn green">Ürünü Kaydet / Güncelle</button></form><p class='small'>Bu fiyat ürünün tamamı içindir; her işçilik aşamasında yeniden hesaplanmaz.</p></div>
    <div class="card"><table><tr><th>ID</th><th>FİRMA</th><th>ÜRÜN</th><th class='right'>FİRMADAN ALINAN FİYAT</th><th>İŞLEM</th></tr>{trs}</table></div>
    <div class="card"><h2>Adet Başı İşçilik ve Kâr Karşılaştırması</h2><p class='small'>Toplam işçilik, bütün adet başı işlerin toplamına paket ücretinin paket içindeki ürün sayısına düşen payı eklenerek hesaplanır.</p><table><tr><th>FİRMA</th><th>ÜRÜN</th><th>PAKET TÜRÜ</th><th class='right'>FİRMADAN ALINAN / ADET</th><th class='right'>ÇALIŞANA VERİLEN / ADET</th><th class='right'>SİZE KALAN / ADET</th></tr>{profit_trs}</table></div>
    <div class="card"><h2>3. Çalışana Verilen İşleri Bölüştür</h2><form method="post" action="/save-work-type"><div class="grid"><div><label>Hangi Firma / Ürün?</label><select name="product_id" required>{opts}</select></div><div><label>Yapılan İş</label><input name="name" placeholder="Örnek: Şal Çoklu Paketleme" required></div><div><label>Ücret Nasıl Hesaplansın?</label><select name="pay_basis"><option value="piece">Ürün adedi başına</option><option value="package">Paket başına</option></select></div><div><label>Çalışana Verilen Ücret</label><input name="worker_price" type="number" step="0.01" min="0" required></div></div><br><button class="btn green">İşçilik Aşamasını Kaydet</button></form><p class='small'>Çoklu paketlemede “Paket başına” seçin. Çalışan paket sayısını ve 3'lü, 6'lı veya 7'li olduğunu seçer.</p></div>
    <div class="card"><table><tr><th>FİRMA</th><th>ÜRÜN</th><th>İŞÇİLİK AŞAMASI</th><th>HESAPLAMA</th><th class='right'>ÇALIŞAN ÜCRETİ</th><th>İŞLEM</th></tr>{wt_trs}</table></div>
    <div class="card"><h2>Silinen Kayıtları Geri Getir</h2><p class='small'>Yanlışlıkla sildiğiniz kaydın karşısındaki yeşil “Geri Getir” düğmesine basın.</p><table><tr><th>FİRMA</th><th>TÜR</th><th>KAYIT</th><th>İŞLEM</th></tr>{deleted_trs}</table></div>
    """
    return page("Firma / Ürün / Fiyat", body)


@app.post("/save-product")
def save_product(firm_id: int = Form(...), name: str = Form(...), firm_price: float = Form(...)):
    name = " ".join(name.strip().split())
    if name:
        exec_db("""INSERT INTO products(firm_id,name,firm_price,worker_price,active,created_at) VALUES(%s,%s,%s,0,1,%s) ON CONFLICT(firm_id,name) DO UPDATE SET firm_price=EXCLUDED.firm_price, active=1""", (firm_id, name, firm_price, now_iso()))
    return RedirectResponse("/products", status_code=303)


@app.post("/save-firm")
def save_firm(name: str = Form(...)):
    name = " ".join(name.strip().split())
    if name:
        key = name.casefold().replace('\u0307', '')
        existing = next((f for f in rows("SELECT id,name FROM firms ORDER BY active DESC,id")
                         if " ".join(f['name'].split()).casefold().replace('\u0307', '') == key), None)
        if existing:
            exec_db("UPDATE firms SET active=1 WHERE id=%s", (existing['id'],))
        else:
            exec_db("INSERT INTO firms(name,active,created_at) VALUES(%s,1,%s) ON CONFLICT(name) DO UPDATE SET active=1", (name, now_iso()))
    return RedirectResponse("/products", status_code=303)


@app.post("/move-product-firm/{pid}")
def move_product_firm(pid: int, firm_id: int = Form(...)):
    exec_db("""UPDATE products p SET firm_id=%s WHERE p.id=%s
               AND NOT EXISTS(SELECT 1 FROM products x WHERE x.firm_id=%s AND x.name=p.name AND x.id<>p.id)""",
            (firm_id, pid, firm_id))
    return RedirectResponse("/products", status_code=303)


@app.post("/save-work-type")
def save_work_type(product_id: int = Form(...), name: str = Form(...), pay_basis: str = Form("piece"), worker_price: float = Form(...)):
    name = " ".join(name.strip().split())
    product = one("SELECT firm_price FROM products WHERE id=%s AND active=1", (product_id,))
    basis = "package" if pay_basis == "package" else "piece"
    current = one("SELECT COALESCE(SUM(worker_price),0) total FROM work_types WHERE product_id=%s AND active=1 AND pay_basis='piece' AND name<>%s", (product_id, name))
    price_is_valid = basis == "package" or num(current["total"]) + worker_price <= num(product["firm_price"] if product else 0)
    if product and name and price_is_valid:
        existing_main = one("SELECT id FROM work_types WHERE product_id=%s AND counts_product=1 LIMIT 1", (product_id,))
        counts_product = 1 if (not existing_main and "katlama" in name.lower()) else 0
        exec_db("""INSERT INTO work_types(product_id,name,worker_price,pay_basis,counts_product,active,created_at) VALUES(%s,%s,%s,%s,%s,1,%s)
                   ON CONFLICT(product_id,name) DO UPDATE SET worker_price=EXCLUDED.worker_price,pay_basis=EXCLUDED.pay_basis,counts_product=EXCLUDED.counts_product,active=1""",
                (product_id, name, worker_price, basis, counts_product, now_iso()))
        return RedirectResponse("/products", status_code=303)
    return RedirectResponse("/products?error=İşçilik toplamı firma fiyatını geçemez", status_code=303)


@app.post("/delete-work-type/{wid}")
def delete_work_type(wid: int):
    exec_db("UPDATE work_types SET active=0 WHERE id=%s", (wid,))
    return RedirectResponse("/products", status_code=303)


@app.post("/set-main-work/{wid}")
def set_main_work(wid: int):
    selected = one("SELECT product_id FROM work_types WHERE id=%s AND active=1", (wid,))
    if selected:
        exec_db("UPDATE work_types SET counts_product=0 WHERE product_id=%s", (selected["product_id"],))
        exec_db("UPDATE work_types SET counts_product=1 WHERE id=%s", (wid,))
    return RedirectResponse("/products", status_code=303)


@app.post("/restore-work-type/{wid}")
def restore_work_type(wid: int):
    exec_db("UPDATE work_types SET active=1 WHERE id=%s", (wid,))
    return RedirectResponse("/products", status_code=303)


@app.post("/delete-product/{pid}")
def delete_product(pid: int):
    exec_db("UPDATE products SET active=0 WHERE id=%s", (pid,))
    return RedirectResponse("/products", status_code=303)


@app.post("/restore-product/{pid}")
def restore_product(pid: int):
    exec_db("UPDATE products SET active=1 WHERE id=%s", (pid,))
    return RedirectResponse("/products", status_code=303)


def delivery_whatsapp_link(record):
    """Prepare a draft; the user chooses the recipient and sends in WhatsApp."""
    message = (
        f"Tarih: {display_date(record['deliv_date'])}\n"
        f"Teslim edilen adet = {int(num(record['firm_qty'])):,}"
    ).replace(",", ".")
    return "https://wa.me/?text=" + quote(message, safe="")


@app.get("/deliveries", response_class=HTMLResponse)
def deliveries():
    products = rows("""SELECT p.id,p.name,f.name firm_name FROM products p JOIN firms f ON f.id=p.firm_id WHERE p.active=1 ORDER BY f.name,p.name""")
    opts = "".join([f"<option value='{p['id']}'>{escape(str(p['firm_name'] or ""))} — {escape(str(p['name'] or ""))}</option>" for p in products])
    data = rows("""SELECT d.id,d.deliv_date,f.name firm_name,p.name product,d.firm_qty,d.firm_qty*d.firm_price amount,COALESCE(d.note,'') note FROM deliveries d JOIN products p ON p.id=d.product_id JOIN firms f ON f.id=d.firm_id_snapshot ORDER BY d.deliv_date DESC,d.id DESC LIMIT 500""")
    trs = "".join([f"<tr><td>{r['id']}</td><td>{display_date(r['deliv_date'])}</td><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td class='right'>{int(num(r['firm_qty']))}</td><td class='right'>{money(r['amount'])}</td><td>{escape(str(r['note'] or ""))}</td><td><a class='btn green' href='{escape(delivery_whatsapp_link(r), quote=True)}' target='_blank' rel='noopener noreferrer'>WhatsApp’tan Gönder</a> <a class='btn yellow' href='/edit-delivery/{r['id']}'>Güncelle</a> <form method='post' action='/delete-delivery/{r['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>" for r in data]) or "<tr><td colspan='8' class='center small'>Teslim kaydı yok.</td></tr>"
    body = f"""<div class="card"><h2>Firma Teslim Gir</h2><form method="post" action="/add-delivery"><div class="grid"><div><label>Tarih (Gün/Ay/Yıl)</label><input name="deliv_date" type="date" value="{today()}" required></div><div><label>Firma / Ürün</label><select name="product_id">{opts}</select></div><div><label>Firma Teslim Adet</label><input name="firm_qty" type="number" min="1" required></div><div style="grid-column:span 2"><label>Not</label><input name="note"></div></div><br><button class="btn green">Teslim Kaydet</button></form></div><div class="card"><table><tr><th>ID</th><th>TARİH</th><th>FİRMA</th><th>ÜRÜN</th><th class='right'>FİRMA TESLİM ADET</th><th class='right'>FİRMA HAKEDİŞ</th><th>NOT</th><th>İŞLEM</th></tr>{trs}</table></div>"""
    return page("Firma Teslim", body)


@app.post("/add-delivery")
def add_delivery(deliv_date: str = Form(...), product_id: int = Form(...), firm_qty: int = Form(...), note: str = Form("")):
    if int(firm_qty) > 0:
        exec_db("INSERT INTO deliveries(deliv_date,worker_id,product_id,firm_qty,worker_qty,note,created_at) VALUES(%s,NULL,%s,%s,0,%s,%s)", (normalize_date(deliv_date), product_id, firm_qty, note, now_iso()))
    return RedirectResponse("/deliveries", status_code=303)



@app.get("/edit-delivery/{did}", response_class=HTMLResponse)
def edit_delivery_form(did: int):
    r = one("""SELECT d.*,p.name product,f.name firm_name FROM deliveries d
        JOIN products p ON p.id=d.product_id JOIN firms f ON f.id=d.firm_id_snapshot
        WHERE d.id=%s""", (did,))
    if not r:
        return RedirectResponse("/deliveries", status_code=303)
    body = f"""<div class='card'><h2>Firma Teslim Kaydı Güncelle</h2>
    <p>{escape(str(r['firm_name']))} — {escape(str(r['product']))} — {display_date(r['deliv_date'])}</p>
    <p>Birim fiyat: {money(r['firm_price'])}</p>
    <form method='post' action='/edit-delivery/{did}'>
    <label>Firma Teslim Adet</label><input name='firm_qty' type='number' min='1' value='{int(r['firm_qty'])}' required>
    <button class='btn green'>Teslimi Güncelle</button></form></div>"""
    return page("Firma Teslim Güncelle", body)


@app.post("/edit-delivery/{did}")
def edit_delivery(did: int, firm_qty: int = Form(...)):
    if firm_qty > 0:
        exec_db("UPDATE deliveries SET firm_qty=%s WHERE id=%s", (firm_qty,did))
    return RedirectResponse("/deliveries", status_code=303)

@app.post("/delete-delivery/{did}")
def delete_delivery(did: int):
    exec_db("DELETE FROM deliveries WHERE id=%s", (did,)); return RedirectResponse("/deliveries", status_code=303)


def get_worker_by_token(token: str):
    # Her link token üzerinden ilgili kişiyi açar.
    return one("SELECT * FROM workers WHERE token=%s AND active=1", (token,))

def worker_balance(worker_id: int, m: Optional[str] = None):
    report_month = m or this_month()
    accounts = worker_month_summary_rows(report_month, worker_id)
    account = accounts[0] if accounts else {}
    today_total = one("SELECT COALESCE(SUM(qty*worker_price),0) earned FROM approved_entries WHERE worker_id=%s AND work_date=%s AND work_date LIKE %s",
        (worker_id,today(),report_month+'%'))
    return dict(earned=account.get('earned',0), paid=account.get('paid',0),
        advance=account.get('advance',0), opening=account.get('opening',0),
        balance=account.get('balance',0), today_earned=today_total['earned'])


@app.get("/w/{token}", response_class=HTMLResponse)
def worker_page(token: str, saved: Optional[str] = None, error: Optional[str] = None, m: Optional[str] = None, deleted: Optional[str] = None):
    worker = get_worker_by_token(token)
    if not worker: return page("Link Geçersiz", "<div class='bad'>Bu çalışan linki geçersiz veya pasif.</div>", nav=False)
    try:
        report_month = datetime.strptime(m or this_month(), "%Y-%m").strftime("%Y-%m")
    except ValueError:
        report_month = this_month()
    work_types = rows("""SELECT wt.id,wt.name,wt.worker_price,wt.pay_basis,p.name product_name,f.name firm_name
                        FROM work_types wt JOIN products p ON p.id=wt.product_id JOIN firms f ON f.id=p.firm_id
                        WHERE wt.active=1 AND p.active=1 ORDER BY f.name,p.name,wt.name""")
    product_opts = "".join([f"<option value='{w['id']}' data-basis='{w['pay_basis']}'>{escape(str(w['firm_name'] or ""))} — {escape(str(w['product_name'] or ""))} — {escape(str(w['name'] or ""))} ({money(w['worker_price'])} / {'paket' if w['pay_basis']=='package' else 'adet'})</option>" for w in work_types])
    total = worker_balance(worker["id"], report_month)
    paid_total = num(total["paid"])
    adv_total = num(total["advance"])
    msg = "<div class='notice'>Adet kaydedildi. Yönetici onayı bekleniyor.</div>" if saved else (f"<div class='bad'>{escape(str(error or ""))}</div>" if error else "")
    if deleted:
        msg = "<div class='notice'>Onaylanmamış adet kaydı silindi.</div>"
    last_rows = rows("""SELECT e.id,e.work_date,f.name firm_name,p.name product_name,COALESCE(wt.name,p.name) product,e.qty,e.package_size,e.qty*e.package_size piece_qty,CASE WHEN wt.pay_basis='package' OR e.package_size>1 THEN 'paket' ELSE 'adet' END unit,CASE WHEN e.approval_status='approved' THEN e.qty*e.worker_price ELSE 0 END earned,e.approval_status,e.approval_note,COALESCE(e.note,'') note FROM entries e JOIN products p ON p.id=e.product_id JOIN firms f ON f.id=e.firm_id_snapshot LEFT JOIN work_types wt ON wt.id=e.work_type_id WHERE e.worker_id=%s AND e.work_date LIKE %s ORDER BY e.work_date DESC,e.id DESC""", (worker["id"], report_month+"%"))
    monthly_groups, daily_groups = {}, {}
    for r in last_rows:
        if r["approval_status"] != "approved": continue
        key = (r["firm_name"], r["product_name"], r["product"], int(num(r["package_size"])))
        for groups, group_key in ((monthly_groups, key), (daily_groups, (str(r["work_date"]),) + key)):
            if group_key not in groups:
                groups[group_key] = dict(r, qty=0, earned=0)
            groups[group_key]["qty"] += num(r["qty"])
            groups[group_key]["earned"] += num(r["earned"])
    monthly_cards, daily_cards = "", ""
    for groups, is_daily in ((monthly_groups, False), (daily_groups, True)):
        for r in groups.values():
            package = int(num(r["package_size"]))
            unit = f"paket ({package}'li)" if package > 1 else "adet"
            context = escape(r["firm_name"]) + " — " + escape(r["product_name"])
            if is_daily:
                daily_cards += f"<div class='record-card'><div class='record-head'><b>{escape(r['product'])}</b><span>{display_date(r['work_date'])}</span></div><div class='small'>{context}</div><div class='record-values'><div class='record-value'><span>Toplam Adet</span><b>{int(r['qty'])} {unit}</b></div><div class='record-value'><span>Hakediş</span><b>{money(r['earned'])}</b></div></div></div>"
            else:
                monthly_cards += f"<div class='kpi'><span>{escape(r['product'])}</span><b>{int(r['qty'])} {unit}</b><div class='small'>{context}</div></div>"
    monthly_cards = monthly_cards or "<p class='small'>Bu ay kayıt yok.</p>"
    daily_cards = daily_cards or "<p class='small'>Bu ay kayıt yok.</p>"
    record_cards = ""
    for r in last_rows:
        is_package = r['unit'] == 'paket'
        first_label = "Paket Sayısı" if is_package else "Yapılan Adet"
        package_value = (f"{int(num(r['package_size']))}'li" if r['package_size']>1 else "İç adet belirsiz") if is_package else "Paket değil"
        piece_display = "Belirsiz" if is_package and r['package_size']<=1 else str(int(num(r['piece_qty'])))
        actions = (f"<div class='record-actions'><a class='btn yellow' href='/w/{token}/edit/{r['id']}'>Güncelle</a><form method='post' action='/w/{token}/delete/{r['id']}'><button class='btn red' type='submit'>Sil</button></form></div>" if r['approval_status'] != 'approved' else "<p class='small'>Onaylı kayıt; düzeltme için yöneticiye başvurun.</p>")
        record_cards += f"""<div class='record-card'><div class='record-head'><b>{escape(str(r['product'] or ""))}</b><div class='record-date'>{display_date(r['work_date'])}</div></div><div class='record-values'><div class='record-value'><span>{first_label}</span><b>{int(num(r['qty']))}</b></div><div class='record-value'><span>Paket Türü</span><b>{package_value}</b></div><div class='record-value'><span>Toplam Ürün</span><b>{piece_display}</b></div><div class='record-value'><span>Onaylı Hakediş</span><b>{money(r['earned'])}</b></div></div>{f"<div class='record-note'>Not: {escape(str(r['note'] or ""))}</div>" if r['note'] else ''}<div class='small'>Durum: {approval_label(r['approval_status'])} {escape(r['approval_note'] or '')}</div>{actions}</div>"""
    if not record_cards:
        record_cards = "<div class='center small'>Henüz kayıt yok.</div>"
    kalan = num(total["balance"])
    awaiting = sum(r['approval_status']=='pending' for r in last_rows)
    returned = sum(r['approval_status']=='rejected' for r in last_rows)
    status_notice = f"<div class='notice'>Bu ay {awaiting} kayıt onay bekliyor; {returned} kayıt iade edildi. Ayrıntılar: Kayıtlarımı Güncelle / Sil.</div>" if awaiting or returned else ''
    body = f"""{msg}{status_notice}<div class="worker-hero"><div class="worker-title">{escape(worker['name'])}</div><div class="worker-sub">{report_month} dönemi — Net kalan = Önceki aydan devir + Onaylı hakediş − Bu ayki ödeme − Bu ayki avans.</div><div class="kpis"><div class="kpi"><span>Bugünkü Kazancım</span><b>{money(total["today_earned"])}</b></div><div class="kpi"><span>Bu Ayki Hakedişim</span><b>{money(total['earned'] if total else 0)}</b></div><div class="kpi"><span>Bu Ayki Ödeme</span><b>{money(paid_total)}</b></div><div class="kpi"><span>Bu Ayki Avans</span><b>{money(adv_total)}</b></div><div class="kpi"><span>Önceki Aydan Devir</span><b>{money(total["opening"])}</b></div><div class="kpi"><span>Net Kalan</span><b>{money(kalan)}</b></div></div></div><div class="card"><h2>Onaylı Aylık İş Adetlerim</h2><form method="get"><label>Ay seç</label><input type="month" name="m" value="{report_month}" required><button class="btn cyan">Göster</button></form><div class="kpis">{monthly_cards}</div></div><div class="card worker-form"><h2>Yapılan İşi Gir</h2><form method="post" action="/w/{token}/add"><div class="grid"><div><label>Tarih (Gün/Ay/Yıl)</label><input name="work_date" type="date" value="{today()}" required></div><div><label>Yapılan İş</label><select id="work_type_id" name="work_type_id" required onchange="paketAlani()">{product_opts}</select></div><div><label id="qty_label">Yapılan Adet / Paket Sayısı</label><input name="qty" type="number" min="1" required autofocus></div><div id="package_box"><label>Pakette Kaç Ürün Var?</label><select name="package_size"><option value="1">Paket sayısı esas (iç adet belirtilmedi)</option><option value="2">2'li</option><option value="3">3'lü</option><option value="4">4'lü</option><option value="6">6'lı</option><option value="7">7'li</option><option value="10">10'lu</option></select></div><div><label>Not</label><input name="note" placeholder="İsteğe bağlı"></div></div><br><button class="btn green" type="submit">ADETİ KAYDET</button></form></div><div class="card"><h2>Onaylı Günlük İş Adetlerim</h2><div class="record-list">{daily_cards}</div></div><div class="card"><details><summary>Kayıtlarımı Güncelle / Sil</summary><div class='record-list'>{record_cards}</div></details></div><script>function paketAlani(){{var s=document.getElementById('work_type_id');var b=s.options[s.selectedIndex]?.dataset.basis==='package';document.getElementById('package_box').style.display=b?'block':'none';document.getElementById('qty_label').textContent=b?'Yapılan Paket Sayısı':'Yapılan Ürün Adedi';}}paketAlani();</script>"""
    return page(worker["name"], body, nav=False)


@app.post("/w/{token}/add")
def worker_add(token: str, work_date: str = Form(...), work_type_id: int = Form(...), qty: int = Form(...), package_size: int = Form(1), note: str = Form("")):
    worker = get_worker_by_token(token)
    work_type = one("""SELECT wt.*,p.firm_price FROM work_types wt JOIN products p ON p.id=wt.product_id
                       WHERE wt.id=%s AND wt.active=1 AND p.active=1""", (work_type_id,))
    if not worker or not work_type or int(qty) <= 0:
        return RedirectResponse(f"/w/{token}?error=Kayıt yapılamadı", status_code=303)
    pack = max(1, int(package_size)) if work_type["pay_basis"] == "package" else 1
    exec_db("INSERT INTO entries(work_date,worker_id,product_id,work_type_id,qty,package_size,firm_price,worker_price,note,created_at,source,approval_status) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'telefon','pending')", (normalize_date(work_date), worker["id"], work_type["product_id"], work_type_id, qty, pack, work_type["firm_price"], work_type["worker_price"], note, now_iso()))
    return RedirectResponse(f"/w/{token}?saved=1", status_code=303)


@app.get("/w/{token}/edit/{eid}", response_class=HTMLResponse)
def worker_edit_form(token: str, eid: int):
    worker = get_worker_by_token(token)
    r = one("SELECT * FROM entries WHERE id=%s", (eid,))
    if not worker or not r or r["worker_id"] != worker["id"] or r["approval_status"] == "approved": return RedirectResponse(f"/w/{token}", status_code=303)
    work_types = rows("""SELECT wt.id,wt.name,wt.pay_basis,p.name product_name FROM work_types wt JOIN products p ON p.id=wt.product_id WHERE wt.active=1 AND p.active=1 ORDER BY p.name,wt.name""")
    opts = "".join([f"<option value='{w['id']}' {'selected' if w['id']==r.get('work_type_id') else ''}>{escape(str(w['product_name'] or ""))} — {escape(str(w['name'] or ""))}</option>" for w in work_types])
    pack_opts = "".join([f"<option value='{n}' {'selected' if n==int(r.get('package_size') or 1) else ''}>{n}'lü</option>" for n in (1,2,3,4,6,7,10)])
    body = f"""<div class='card worker-form'><h2>Kayıt Güncelle</h2><form method='post' action='/w/{token}/edit/{eid}'><div class='grid'><div><label>Tarih (Gün/Ay/Yıl)</label><input name='work_date' type='date' value='{r['work_date']}'></div><div><label>Yapılan İş</label><select name='work_type_id'>{opts}</select></div><div><label>Adet / Paket Sayısı</label><input name='qty' type='number' min='1' value='{r['qty']}'></div><div><label>Paket İçi Adet</label><select name='package_size'>{pack_opts}</select></div><div><label>Not</label><input name='note' value='{escape(str(r['note'] or ''))}'></div></div><br><button class='btn green'>Güncelle</button></form></div>"""
    return page("Kayıt Güncelle", body, nav=False)


@app.post("/w/{token}/edit/{eid}")
def worker_edit(token: str, eid: int, work_date: str = Form(...), work_type_id: int = Form(...), qty: int = Form(...), package_size: int = Form(1), note: str = Form("")):
    worker = get_worker_by_token(token)
    work_type = one("""SELECT wt.*,p.firm_price FROM work_types wt JOIN products p ON p.id=wt.product_id WHERE wt.id=%s""", (work_type_id,))
    previous = one("SELECT * FROM entries WHERE id=%s AND worker_id=%s", (eid,worker["id"])) if worker else None
    if previous and worker and work_type and int(qty) > 0 and previous["approval_status"] != "approved":
        if previous.get("work_type_id")==work_type_id and previous["product_id"]==work_type["product_id"]:
            work_type = dict(work_type,worker_price=previous["worker_price"],firm_price=previous["firm_price"])
        pack = max(1, int(package_size)) if work_type["pay_basis"] == "package" else 1
        exec_db("UPDATE entries SET work_date=%s, product_id=%s, work_type_id=%s, qty=%s, package_size=%s, firm_price=%s, worker_price=%s, note=%s, approval_status='pending', approval_note='', approval_revision=approval_revision+1 WHERE id=%s AND worker_id=%s AND approval_status<>'approved' AND approval_revision=%s", (normalize_date(work_date), work_type["product_id"], work_type_id, qty, pack, work_type["firm_price"], work_type["worker_price"], note, eid, worker["id"], previous["approval_revision"]))
    return RedirectResponse(f"/w/{token}", status_code=303)


@app.post("/w/{token}/delete/{eid}")
def worker_delete(token: str, eid: int):
    worker = get_worker_by_token(token)
    if not worker:
        return RedirectResponse(f"/w/{token}", status_code=303)
    deleted_id = exec_db("DELETE FROM entries WHERE id=%s AND worker_id=%s AND approval_status<>'approved' RETURNING id", (eid, worker["id"]))
    if deleted_id is None:
        return RedirectResponse(f"/w/{token}?error=" + quote("Kayıt bulunamadı, silindi veya yönetici tarafından onaylandı."), status_code=303)
    return RedirectResponse(f"/w/{token}?deleted={deleted_id}&v={secrets.token_hex(4)}", status_code=303)


@app.get("/edit-entry/{eid}", response_class=HTMLResponse)
def edit_entry_form(eid: int):
    r = one("SELECT * FROM entries WHERE id=%s", (eid,));
    if not r: return RedirectResponse("/dashboard", status_code=303)
    workers = rows("SELECT id,name FROM workers WHERE active=1 ORDER BY name")
    work_types = rows("""SELECT wt.id,wt.name,wt.pay_basis,p.name product_name FROM work_types wt JOIN products p ON p.id=wt.product_id WHERE wt.active=1 AND p.active=1 ORDER BY p.name,wt.name""")
    wopts = "".join([f"<option value='{w['id']}' {'selected' if w['id']==r['worker_id'] else ''}>{escape(str(w['name'] or ""))}</option>" for w in workers])
    popts = "".join([f"<option value='{w['id']}' {'selected' if w['id']==r.get('work_type_id') else ''}>{escape(str(w['product_name'] or ""))} — {escape(str(w['name'] or ""))}</option>" for w in work_types])
    pack_opts = "".join([f"<option value='{n}' {'selected' if n==int(r.get('package_size') or 1) else ''}>{n}'lü</option>" for n in (1,2,3,4,6,7,10)])
    body = f"""<div class='card'><h2>Çalışan Kaydı Güncelle</h2><form method='post' action='/edit-entry/{eid}'><div class='grid'><div><label>Tarih (Gün/Ay/Yıl)</label><input name='work_date' type='date' value='{r['work_date']}'></div><div><label>Çalışan</label><select name='worker_id'>{wopts}</select></div><div><label>Yapılan İş</label><select name='work_type_id'>{popts}</select></div><div><label>Adet / Paket Sayısı</label><input name='qty' type='number' min='1' value='{r['qty']}'></div><div><label>Paket İçi Adet</label><select name='package_size'>{pack_opts}</select></div><div><label>Not</label><input name='note' value='{escape(str(r['note'] or ''))}'></div></div><br><button class='btn green'>Güncelle</button></form></div>"""
    return page("Çalışan Kaydı Güncelle", body)


@app.post("/edit-entry/{eid}")
def edit_entry(eid: int, work_date: str = Form(...), worker_id: int = Form(...), work_type_id: int = Form(...), qty: int = Form(...), package_size: int = Form(1), note: str = Form("")):
    work_type = one("""SELECT wt.*,p.firm_price FROM work_types wt JOIN products p ON p.id=wt.product_id WHERE wt.id=%s""", (work_type_id,))
    previous = one("SELECT * FROM entries WHERE id=%s", (eid,))
    if previous and work_type and int(qty) > 0:
        if previous.get("work_type_id")==work_type_id and previous["product_id"]==work_type["product_id"]:
            work_type = dict(work_type,worker_price=previous["worker_price"],firm_price=previous["firm_price"])
        pack = max(1, int(package_size)) if work_type["pay_basis"] == "package" else 1
        exec_db("UPDATE entries SET work_date=%s, worker_id=%s, product_id=%s, work_type_id=%s, qty=%s, package_size=%s, firm_price=%s, worker_price=%s, note=%s, approval_revision=approval_revision+1 WHERE id=%s AND approval_revision=%s", (normalize_date(work_date), worker_id, work_type["product_id"], work_type_id, qty, pack, work_type["firm_price"], work_type["worker_price"], note, eid, previous["approval_revision"]))
    return RedirectResponse("/production-control" if previous and previous['approval_status'] != 'approved' else "/dashboard", status_code=303)


@app.post("/delete-entry/{entry_id}")
def delete_entry(entry_id: int):
    exec_db("DELETE FROM entries WHERE id=%s", (entry_id,)); return RedirectResponse("/dashboard", status_code=303)


@app.get("/expenses", response_class=HTMLResponse)
def expenses():
    total = one("SELECT COALESCE(SUM(amount),0) total FROM expenses")["total"] or 0
    data = rows("SELECT * FROM expenses ORDER BY exp_date DESC,id DESC LIMIT 500")
    trs = "".join([f"<tr><td>{r['id']}</td><td>{display_date(r['exp_date'])}</td><td>{escape(str(r['category'] or ""))}</td><td class='right'>{money(r['amount'])}</td><td>{escape(str(r['note'] or ''))}</td><td><form method='post' action='/delete-expense/{r['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>" for r in data]) or "<tr><td colspan='6' class='center small'>Masraf yok.</td></tr>"
    body = f"""<div class="kpis three"><div class="kpi"><span>Genel Masraf Toplamı</span><b>{money(total)}</b></div><div class="kpi"><span>Tarih Filtresi</span><b>Yok</b></div><div class="kpi"><span>Kayıt</span><b>Her Giriş Ayrı</b></div></div><div class="card"><h2>Masraf Ekle</h2><form method="post" action="/add-expense"><div class="grid"><div><label>Tarih (Gün/Ay/Yıl)</label><input name="exp_date" type="date" value="{today()}" required></div><div><label>Kategori</label><input name="category" required></div><div><label>Tutar</label><input name="amount" type="number" step="0.01" min="0" required></div><div style="grid-column:span 2"><label>Not</label><input name="note"></div></div><br><button class="btn green">Masraf Kaydet</button></form></div><div class="card"><table><tr><th>ID</th><th>TARİH</th><th>KATEGORİ</th><th class='right'>TUTAR</th><th>NOT</th><th>İŞLEM</th></tr>{trs}</table></div>"""
    return page("Masraflar", body)


@app.post("/add-expense")
def add_expense(exp_date: str = Form(...), category: str = Form(...), amount: float = Form(...), note: str = Form("")):
    exec_db("INSERT INTO expenses(exp_date,category,amount,note,created_at) VALUES(%s,%s,%s,%s,%s)", (normalize_date(exp_date), category, amount, note, now_iso())); return RedirectResponse("/expenses", status_code=303)


@app.post("/delete-expense/{eid}")
def delete_expense(eid: int):
    exec_db("DELETE FROM expenses WHERE id=%s", (eid,)); return RedirectResponse("/expenses", status_code=303)


@app.get("/payments", response_class=HTMLResponse)
def payments(m: Optional[str] = None, bulk_checked: bool = False):
    workers = rows("SELECT id,name FROM workers WHERE active=1 ORDER BY name")
    opts = "".join([f"<option value='{w['id']}'>{escape(str(w['name'] or ""))}</option>" for w in workers])
    data = rows("""SELECT p.id,p.pay_date,w.name worker,p.amount,COALESCE(p.note,'') note FROM payments p JOIN workers w ON w.id=p.worker_id ORDER BY p.pay_date DESC,p.id DESC LIMIT 500""")
    trs = "".join([f"<tr><td>{r['id']}</td><td>{display_date(r['pay_date'])}</td><td>{escape(str(r['worker'] or ""))}</td><td class='right'>{money(r['amount'])}</td><td>{escape(str(r['note'] or ""))}</td><td><form method='post' action='/delete-payment/{r['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>" for r in data]) or "<tr><td colspan='6' class='center small'>Ödeme yok.</td></tr>"
    advdata = rows("""SELECT a.id,a.adv_date,w.name worker,a.amount,COALESCE(a.note,'') note FROM advances a JOIN workers w ON w.id=a.worker_id ORDER BY a.adv_date DESC,a.id DESC LIMIT 500""")
    advtrs = "".join([f"<tr><td>{r['id']}</td><td>{display_date(r['adv_date'])}</td><td>{escape(str(r['worker'] or ""))}</td><td class='right'>{money(r['amount'])}</td><td>{escape(str(r['note'] or ""))}</td><td><form method='post' action='/delete-advance/{r['id']}' style='display:inline'><button class='btn red' type='submit'>Sil</button></form></td></tr>" for r in advdata]) or "<tr><td colspan='6' class='center small'>Avans yok.</td></tr>"
    body = f"""<div class="card"><h2>Çalışan Ödemesi</h2><form method="post" action="/add-payment"><div class="grid"><div><label>Tarih (Gün/Ay/Yıl)</label><input name="pay_date" type="date" value="{today()}" required></div><div><label>Çalışan</label><select name="worker_id">{opts}</select></div><div><label>Ödeme Tutarı</label><input name="amount" type="number" step="0.01" min="0" required></div><div style="grid-column:span 2"><label>Not</label><input name="note"></div></div><br><button class="btn green">Ödeme Kaydet</button></form></div><div class="card"><h2>Çalışan Avansı</h2><form method="post" action="/add-advance"><div class="grid"><div><label>Tarih (Gün/Ay/Yıl)</label><input name="adv_date" type="date" value="{today()}" required></div><div><label>Çalışan</label><select name="worker_id">{opts}</select></div><div><label>Avans Tutarı</label><input name="amount" type="number" step="0.01" min="0" required></div><div style="grid-column:span 2"><label>Not</label><input name="note"></div></div><br><button class="btn yellow">Avans Kaydet</button></form></div><div class="card"><h2>Ödemeler</h2><table><tr><th>ID</th><th>TARİH</th><th>ÇALIŞAN</th><th class='right'>ÖDEME</th><th>NOT</th><th>İŞLEM</th></tr>{trs}</table></div><div class="card"><h2>Avanslar</h2><table><tr><th>ID</th><th>TARİH</th><th>ÇALIŞAN</th><th class='right'>AVANS</th><th>NOT</th><th>İŞLEM</th></tr>{advtrs}</table></div><div class="card"><h2>Çalışan Genel Özeti</h2>{entries_table(last_entries(500))}</div>"""
    report_month = m or this_month()
    month_form = f"""<div class="card"><h2>Toplu Çalışan Ödemesi</h2>
    <form method="get" action="/payments"><label for="bulk-month">Ödeme ayı</label>
    <input id="bulk-month" type="month" name="m" value="{report_month}" max="{this_month()}" required style="max-width:200px">
    <button class="btn cyan">Kalan Tutarları Göster</button></form>"""
    bulk = month_form
    if bulk_checked:
        bulk += "<p role='status'>Toplu işlem tamamlandı. Yalnızca tutarı değişmemiş, ödenecek bakiyesi olan seçili çalışanlara kayıt eklendi. Kayıtları aşağıdaki Ödemeler tablosundan kontrol edebilirsin.</p>"
    if m and m <= this_month():
        active = {w['id'] for w in workers}
        choices = []
        for r in worker_month_summary_rows(m):
            amount = round(num(r['balance']), 2)
            if r['worker_id'] in active and amount > 0:
                choices.append(f"""<label style="display:block"><input type="checkbox" name="selected" value="{r['worker_id']}:{amount:.2f}" style="width:auto"> {escape(r['worker'])} — {money(amount)}</label>""")
        if choices:
            pay_date = bulk_payment_date(m)
            bulk += f"""<p>Seçilen ayın kalan bakiyesi, önceki aylardan devreden tutar dahil. Kayıt tarihi: {display_date(pay_date)}.</p>
            <form method="post" action="/add-bulk-payment"><input type="hidden" name="m" value="{m}">
            {''.join(choices)}<button class="btn green">İşaretlilerin Ödemesini Kaydet</button></form>"""
        else:
            bulk += "<p>Bu ay ödenecek bakiyesi olan aktif çalışan yok.</p>"
    body = bulk + "</div>" + body
    return page("Ödemeler", body)


def bulk_payment_date(m):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", m):
        raise HTTPException(status_code=400, detail="Geçerli bir ödeme ayı seçin.")
    start = normalize_date(m + "-01")
    today_date = today()
    if start[:7] > today_date[:7]:
        raise HTTPException(status_code=400, detail="Gelecek aya toplu ödeme kaydedilemez.")
    if start[:7] == today_date[:7]:
        return today_date
    year, month_number = map(int, m.split("-"))
    next_month = date(year + (month_number == 12), month_number % 12 + 1, 1)
    return date.fromordinal(next_month.toordinal() - 1).isoformat()


@app.post("/add-bulk-payment")
def add_bulk_payment(m: str = Form(...), selected: list[str] = Form(default=[])):
    pay_date = bulk_payment_date(m)
    if not selected:
        return RedirectResponse(f"/payments?m={m}", status_code=303)
    expected = {}
    for value in selected:
        if not re.fullmatch(r"[1-9][0-9]{0,9}:[0-9]{1,14}[.][0-9]{2}", value):
            raise HTTPException(status_code=400, detail="Çalışan seçimini yenileyin.")
        worker_id, amount = value.split(":")
        if int(worker_id) > 2147483647:
            raise HTTPException(status_code=400, detail="Geçersiz çalışan.")
        expected[int(worker_id)] = amount
    year, month_number = map(int, m.split("-"))
    cutoff = date(year + (month_number == 12), month_number % 12 + 1, 1).isoformat()
    # exec_db serializes writes; this statement rechecks the displayed balances under its lock.
    exec_db("""
        INSERT INTO payments(pay_date,worker_id,amount,note,created_at)
        SELECT %s,w.id,s.amount,%s,%s
        FROM unnest(%s::integer[], %s::numeric[]) AS s(id,amount)
        JOIN workers w ON w.id=s.id AND w.active=1
        CROSS JOIN LATERAL (
            SELECT ROUND(COALESCE(SUM(t.amount),0)::numeric,2) AS balance
            FROM (
                SELECT qty*worker_price AS amount FROM approved_entries WHERE worker_id=w.id AND work_date<%s
                UNION ALL SELECT -amount FROM advances WHERE worker_id=w.id AND adv_date<%s
                UNION ALL SELECT -amount FROM payments WHERE worker_id=w.id AND pay_date<%s
            ) t
        ) b
        WHERE b.balance=s.amount AND s.amount>0
    """, (pay_date, "Toplu çalışan ödemesi — " + m, now_iso(), list(expected), list(expected.values()),
          cutoff, cutoff, cutoff))
    return RedirectResponse(f"/payments?m={m}&bulk_checked=1", status_code=303)


@app.post("/add-payment")
def add_payment(pay_date: str = Form(...), worker_id: int = Form(...), amount: float = Form(...), note: str = Form("")):
    exec_db("INSERT INTO payments(pay_date,worker_id,amount,note,created_at) VALUES(%s,%s,%s,%s,%s)", (normalize_date(pay_date), worker_id, amount, note, now_iso())); return RedirectResponse("/payments", status_code=303)


@app.post("/delete-payment/{pid}")
def delete_payment(pid: int): exec_db("DELETE FROM payments WHERE id=%s", (pid,)); return RedirectResponse("/payments", status_code=303)


@app.post("/add-advance")
def add_advance(adv_date: str = Form(...), worker_id: int = Form(...), amount: float = Form(...), note: str = Form("")):
    exec_db("INSERT INTO advances(adv_date,worker_id,amount,note,created_at) VALUES(%s,%s,%s,%s,%s)", (normalize_date(adv_date), worker_id, amount, note, now_iso())); return RedirectResponse("/payments", status_code=303)


@app.post("/delete-advance/{aid}")
def delete_advance(aid: int): exec_db("DELETE FROM advances WHERE id=%s", (aid,)); return RedirectResponse("/payments", status_code=303)


def firm_account_summary(m: Optional[str] = None, firm_id: Optional[int] = None):
    start = m + '-01' if m else '0000-01-01'
    if m:
        d = datetime.strptime(m, '%Y-%m')
        end = date(d.year + (d.month == 12), 1 if d.month == 12 else d.month + 1, 1).isoformat()
    else:
        end = '9999-12-31'
    return rows("""
        SELECT f.id,f.name firm_name,
          COALESCE(d.earned,0) earned,COALESCE(r.collected,0) collected,
          COALESCE(r.advance,0) advance,
          COALESCE(d.opening,0)-COALESCE(r.opening,0) opening,
          COALESCE(d.opening,0)-COALESCE(r.opening,0)+COALESCE(d.earned,0)
            -COALESCE(r.collected,0)-COALESCE(r.advance,0) balance
        FROM firms f
        LEFT JOIN (
          SELECT d.firm_id_snapshot firm_id,
            SUM(CASE WHEN d.deliv_date>=%s THEN d.firm_qty*d.firm_price ELSE 0 END) earned,
            SUM(CASE WHEN d.deliv_date<%s THEN d.firm_qty*d.firm_price ELSE 0 END) opening
          FROM deliveries d JOIN products p ON p.id=d.product_id
          WHERE d.deliv_date<%s GROUP BY d.firm_id_snapshot
        ) d ON d.firm_id=f.id
        LEFT JOIN (
          SELECT firm_id,
            SUM(CASE WHEN receipt_date>=%s AND kind='payment' THEN amount ELSE 0 END) collected,
            SUM(CASE WHEN receipt_date>=%s AND kind='advance' THEN amount ELSE 0 END) advance,
            SUM(CASE WHEN receipt_date<%s THEN amount ELSE 0 END) opening
          FROM firm_receipts WHERE receipt_date<%s GROUP BY firm_id
        ) r ON r.firm_id=f.id
        WHERE (%s IS NULL OR f.id=%s)
          AND (f.active=1 OR d.firm_id IS NOT NULL OR r.firm_id IS NOT NULL)
        ORDER BY f.name,f.id
    """, (start,start,end,start,start,start,end,firm_id,firm_id))


def firm_receipt_detail(m: Optional[str] = None, firm_id: Optional[int] = None):
    return rows("""SELECT r.*,f.name firm_name FROM firm_receipts r
        JOIN firms f ON f.id=r.firm_id
        WHERE (%s IS NULL OR r.firm_id=%s) AND (%s IS NULL OR r.receipt_date LIKE %s)
        ORDER BY r.receipt_date DESC,r.id DESC""",
        (firm_id,firm_id,m,(m+'%') if m else None))


def firm_account_table(accounts):
    trs = ''.join(f"<tr><td>{escape(r['firm_name'])}</td><td class='right'>{money(r['opening'])}</td><td class='right'>{money(r['earned'])}</td><td class='right'>{money(r['collected'])}</td><td class='right'>{money(r['advance'])}</td><td class='right'>{money(r['balance'])}</td></tr>" for r in accounts)
    totals = ''.join(f"<th class='right'>{money(sum(num(r[k]) for r in accounts))}</th>" for k in ('opening','earned','collected','advance','balance'))
    return f"<div class='card'><h2>Firma Alacak Hesabı</h2><p class='small'>Kalan alacak = Önceki dönemden devir + Hakediş − Tahsilat − Alınan avans. Eksi bakiye, hakedişi aşan ödeme alındığını gösterir.</p><div class='table-wrap'><table class='firm-money-table'><tr><th>FİRMA</th><th class='right'>DEVİR</th><th class='right'>HAKEDİŞ</th><th class='right'>TAHSİLAT</th><th class='right'>ALINAN AVANS</th><th class='right'>KALAN ALACAK / SONRAKİ AYA DEVİR</th></tr>{trs}<tr><th>TOPLAM</th>{totals}</tr></table></div></div>"


def firm_receipt_table(receipts, allow_delete=False):
    trs = ''
    for r in receipts:
        kind = 'Alınan Avans' if r['kind']=='advance' else 'Tahsilat'
        action = f"<td><form method='post' action='/firm-receipts/{r['id']}/delete'><button class='btn red'>Sil</button></form></td>" if allow_delete else ''
        trs += f"<tr><td>{display_date(r['receipt_date'])}</td><td>{escape(r['firm_name'])}</td><td>{kind}</td><td class='right'>{money(r['amount'])}</td><td>{escape(r['note'] or '')}</td>{action}</tr>"
    return f"<div class='card'><h2>Firmadan Alınan Ödemeler ve Avanslar</h2><div class='table-wrap'><table class='firm-money-table'><tr><th>TARİH</th><th>FİRMA</th><th>İŞLEM</th><th class='right'>TUTAR</th><th>AÇIKLAMA</th>{'<th>İŞLEM</th>' if allow_delete else ''}</tr>{trs}</table></div></div>"


@app.get('/firm-receipts', response_class=HTMLResponse)
def firm_receipts_page(saved: Optional[str] = None, error: Optional[str] = None):
    opts = ''.join(f"<option value='{r['id']}'>{escape(r['name'])}</option>" for r in rows('SELECT id,name FROM firms WHERE active=1 ORDER BY name,id'))
    msg = f"<div class='bad'>{escape(error)}</div>" if error else ("<div class='notice'>İşlem tamamlandı. Firma bakiyesi güncellendi.</div>" if saved else '')
    body = f"""{msg}<div class='card'><h2>Firma Tahsilatı / Alınan Avans</h2><form method='post' action='/firm-receipts/add'><div class='grid'><div><label>Firma</label><select name='firm_id' required>{opts}</select></div><div><label>Tarih</label><input type='date' name='receipt_date' value='{today()}' required></div><div><label>İşlem Türü</label><select name='kind'><option value='payment'>Tahsilat</option><option value='advance'>Alınan Avans</option></select></div><div><label>Tutar (TL)</label><input type='number' name='amount' step='0.01' min='0.01' required></div><div><label>Açıklama</label><input name='note'></div></div><p>Alınan parayı yalnızca bir kez kaydet. Önceden kaydedilen avansı tekrar tahsilat olarak girme.</p><button class='btn green'>Kaydet</button></form></div>"""
    body += firm_account_table(firm_account_summary())
    body += firm_receipt_table(firm_receipt_detail(), allow_delete=True)
    return page('Firma Tahsilat ve Avansları', body)


@app.post('/firm-receipts/add')
def add_firm_receipt(firm_id: int = Form(...), receipt_date: str = Form(...), kind: str = Form(...), amount: float = Form(...), note: str = Form('')):
    receipt_date = normalize_date(receipt_date)
    try:
        datetime.strptime(receipt_date, '%Y-%m-%d')
        valid = math.isfinite(amount) and amount>0 and kind in ('payment','advance')
    except ValueError:
        valid = False
    if not valid or not one('SELECT id FROM firms WHERE id=%s AND active=1', (firm_id,)):
        return RedirectResponse('/firm-receipts?error='+quote('Firma, tarih, işlem türü ve pozitif tutarı kontrol edin.'), status_code=303)
    exec_db('INSERT INTO firm_receipts(firm_id,receipt_date,kind,amount,note,created_at) VALUES(%s,%s,%s,%s,%s,%s)', (firm_id,receipt_date,kind,amount,note,now_iso()))
    return RedirectResponse('/month/firms?m='+receipt_date[:7]+'&firm_id='+str(firm_id), status_code=303)


@app.post('/firm-receipts/{rid}/delete')
def delete_firm_receipt(rid: int):
    exec_db('DELETE FROM firm_receipts WHERE id=%s', (rid,))
    return RedirectResponse('/firm-receipts?saved=1', status_code=303)




def firm_month_summary(m: str, firm_id: Optional[int] = None):
    return rows("""
        SELECT f.id firm_id,f.name firm_name,
               COALESCE(d.delivered_qty,0) delivered_qty,
               COALESCE(d.revenue,0) revenue,
               COALESCE(e.labor,0) labor,
               COALESCE(d.revenue,0)-COALESCE(e.labor,0) profit
        FROM firms f
        LEFT JOIN (
            SELECT d.firm_id_snapshot firm_id,SUM(d.firm_qty) delivered_qty,SUM(d.firm_qty*d.firm_price) revenue
            FROM deliveries d JOIN products p ON p.id=d.product_id
            WHERE d.deliv_date LIKE %s GROUP BY d.firm_id_snapshot
        ) d ON d.firm_id=f.id
        LEFT JOIN (
            SELECT e.firm_id_snapshot firm_id,SUM(e.qty*e.worker_price) labor
            FROM approved_entries e JOIN products p ON p.id=e.product_id
            WHERE e.work_date LIKE %s GROUP BY e.firm_id_snapshot
        ) e ON e.firm_id=f.id
        WHERE (%s IS NULL OR f.id=%s) AND (f.active=1 OR %s IS NOT NULL) AND (COALESCE(d.revenue,0)<>0 OR COALESCE(e.labor,0)<>0)
        ORDER BY f.name
    """, (m+"%",m+"%",firm_id,firm_id,firm_id))


def worker_month_detail(m: str, worker_id: Optional[int] = None):
    return rows("""
        SELECT e.work_date,w.id worker_id,w.name worker,f.name firm_name,p.name product,wt.name work_type,
               e.package_size,SUM(e.qty) qty,SUM(e.qty*e.package_size) product_qty,
               e.worker_price,SUM(e.qty*e.worker_price) earned
        FROM approved_entries e
        JOIN workers w ON w.id=e.worker_id
        JOIN products p ON p.id=e.product_id
        JOIN firms f ON f.id=e.firm_id_snapshot
        LEFT JOIN work_types wt ON wt.id=e.work_type_id
        WHERE e.work_date LIKE %s AND (%s IS NULL OR e.worker_id=%s)
        GROUP BY e.work_date,w.id,w.name,f.name,p.name,wt.name,e.package_size,e.worker_price
        ORDER BY w.name,e.work_date,wt.name
    """, (m+"%",worker_id,worker_id))


def worker_month_summary_rows(m: str, worker_id: Optional[int] = None):
    start = m + '-01'
    d = datetime.strptime(m, '%Y-%m')
    end = date(d.year + (d.month == 12), 1 if d.month == 12 else d.month + 1, 1).isoformat()
    return rows("""
        WITH movements AS (
          SELECT worker_id,work_date dt,qty*worker_price earned,0::double precision advance,0::double precision paid FROM approved_entries
          UNION ALL SELECT worker_id,adv_date,0,amount,0 FROM advances
          UNION ALL SELECT worker_id,pay_date,0,0,amount FROM payments
        ), totals AS (
          SELECT worker_id,
            SUM(CASE WHEN dt<%s THEN earned-advance-paid ELSE 0 END) opening,
            SUM(CASE WHEN dt>=%s THEN earned ELSE 0 END) earned,
            SUM(CASE WHEN dt>=%s THEN advance ELSE 0 END) advance,
            SUM(CASE WHEN dt>=%s THEN paid ELSE 0 END) paid,
            SUM(earned-advance-paid) balance
          FROM movements WHERE dt<%s GROUP BY worker_id
        )
        SELECT w.id worker_id,w.name worker,t.opening,t.earned,t.advance,t.paid,t.balance
        FROM workers w JOIN totals t ON t.worker_id=w.id
        WHERE (%s IS NULL OR w.id=%s)
          AND (t.opening<>0 OR t.earned<>0 OR t.advance<>0 OR t.paid<>0)
        ORDER BY w.name
    """, (start,start,start,start,end,worker_id,worker_id))


def worker_account_table(accounts):
    columns = ('opening','earned','advance','paid','balance')
    trs = ''.join("<tr><td>" + escape(r['worker']) + "</td>" + ''.join(
        f"<td class='right'>{money(r[k])}</td>" for k in columns) + "</tr>" for r in accounts)
    totals = ''.join(f"<th class='right'>{money(sum(num(r[k]) for r in accounts))}</th>" for k in columns)
    return "<div class='card'><h2>Çalışan Borç ve Devir Hesabı</h2><div class='table-wrap'><table><tr><th>ÇALIŞAN</th><th class='right'>ÖNCEKİ AYDAN DEVİR</th><th class='right'>BU AY HAKEDİŞ</th><th class='right'>BU AY AVANS</th><th class='right'>BU AY ÖDEME</th><th class='right'>KALAN BORÇ / SONRAKİ AYA DEVİR</th></tr>" + trs + "<tr><th>TOPLAM</th>" + totals + "</tr></table></div></div>"


def firm_month_detail(m: str, firm_id: Optional[int] = None):
    return rows("""
        SELECT d.deliv_date,f.name firm_name,p.name product,SUM(d.firm_qty) qty,
               d.firm_price,SUM(d.firm_qty*d.firm_price) amount
        FROM deliveries d
        JOIN products p ON p.id=d.product_id
        JOIN firms f ON f.id=d.firm_id_snapshot
        WHERE d.deliv_date LIKE %s AND (%s IS NULL OR f.id=%s)
        GROUP BY d.deliv_date,f.id,f.name,p.name,d.firm_price
        ORDER BY f.name,d.deliv_date,p.name
    """, (m+"%",firm_id,firm_id))


@app.get("/month", response_class=HTMLResponse)
def month(m: Optional[str] = None):
    m = m or this_month(); sm = month_summary(m)
    firm_rows = firm_month_summary(m)
    firm_trs = "".join([f"<tr><td>{escape(str(r['firm_name'] or ""))}</td><td class='right'>{int(num(r['delivered_qty']))}</td><td class='right'>{money(r['revenue'])}</td><td class='right'>{money(r['labor'])}</td><td class='right'>{money(r['profit'])}</td></tr>" for r in firm_rows]) or "<tr><td colspan='5' class='center small'>Bu ay firma kaydı yok.</td></tr>"
    worker_rows = worker_month_detail(m)
    worker_trs = "".join([f"<tr><td>{display_date(r['work_date'])}</td><td>{escape(str(r['worker'] or ""))}</td><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td>{escape(str(r['work_type'] or r['product'] or ''))}</td><td class='right'>{int(num(r['qty']))}</td><td class='right'>{int(num(r['package_size'])) if int(num(r['package_size']))>1 else '-'}</td><td class='right'>{int(num(r['product_qty']))}</td><td class='right'>{money(r['worker_price'])}</td><td class='right'>{money(r['earned'])}</td></tr>" for r in worker_rows]) or "<tr><td colspan='10' class='center small'>Bu ay çalışan işi yok.</td></tr>"
    worker_summary = worker_month_summary_rows(m)
    worker_summary_trs = "".join([f"<tr><td>{escape(str(r['worker'] or ""))}</td><td class='right'>{money(r['earned'])}</td><td class='right'>{money(r['advance'])}</td><td class='right'>{money(r['paid'])}</td><td class='right'>{money(r['balance'])}</td></tr>" for r in worker_summary]) or "<tr><td colspan='5' class='center small'>Bu ay çalışan hesabı yok.</td></tr>"
    firm_daily_rows = firm_month_detail(m)
    firm_daily_trs = "".join([f"<tr><td>{display_date(r['deliv_date'])}</td><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td class='right'>{int(num(r['qty']))}</td><td class='right'>{money(r['firm_price'])}</td><td class='right'>{money(r['amount'])}</td></tr>" for r in firm_daily_rows]) or "<tr><td colspan='6' class='center small'>Bu ay firma teslimi yok.</td></tr>"
    body = f"""<div class="card"><form method="get" action="/month"><label>Ay seç: YYYY-AA</label><input name="m" value="{m}" style="max-width:180px;display:inline-block"> <button class="btn green">Hesapla</button> <a class="btn yellow" href="/export-month?m={m}">Excel Rapor Al</a> <a class="btn cyan" href="/month/workers?m={m}">Çalışan Aylık Raporu</a> <a class="btn purple" href="/month/firms?m={m}">Firma Aylık Raporu</a></form></div><div class="kpis"><div class="kpi"><span>Firma Teslim Adet</span><b>{int(num(sm['qty']))}</b></div><div class="kpi"><span>Firma Hak Ediş</span><b>{money(sm['revenue'])}</b></div><div class="kpi"><span>İşçilik / Net Kalan</span><b>{money(sm['labor'])}</b></div><div class="kpi"><span>Masraflar</span><b>{money(sm['expense'])}</b></div><div class="kpi"><span>Net Kazanç</span><b>{money(sm['net'])}</b></div></div><div class="card"><h2>Firma Bazlı Aylık Kâr Özeti</h2><p class='small'>Firma brüt kârı = Firmadan alınacak ücret − o firmaya ait çalışan hakedişleri. Genel masraflar bu tabloda düşülmez.</p><table><tr><th>FİRMA</th><th class='right'>TESLİM ADET</th><th class='right'>FİRMA HAKEDİŞİ</th><th class='right'>ÇALIŞAN ÜCRETİ</th><th class='right'>SİZE KALAN BRÜT KÂR</th></tr>{firm_trs}</table></div><div class="card"><h2>Çalışan Bazlı Aylık Hesap Özeti</h2><table><tr><th>ÇALIŞAN</th><th class="right">TOPLAM HAKEDİŞ</th><th class="right">AVANS</th><th class="right">ÖDEME</th><th class="right">KALAN BAKİYE</th></tr>{worker_summary_trs}</table></div><div class="card"><h2>Çalışan Bazlı Gün Gün Aylık Döküm</h2><div class="table-wrap"><table><tr><th>TARİH</th><th>ÇALIŞAN</th><th>FİRMA</th><th>ÜRÜN</th><th>YAPILAN İŞ</th><th class="right">ADET / PAKET</th><th class="right">PAKET İÇİ</th><th class="right">ÜRÜN ADEDİ</th><th class="right">BİRİM ÜCRET</th><th class="right">HAKEDİŞ</th></tr>{worker_trs}</table></div></div><div class="card"><h2>Firma Bazlı Gün Gün Aylık Döküm</h2><div class="table-wrap"><table><tr><th>TARİH</th><th>FİRMA</th><th>ÜRÜN</th><th class="right">TESLİM ADET</th><th class="right">BİRİM FİYAT</th><th class="right">FİRMA HAKEDİŞİ</th></tr>{firm_daily_trs}</table></div></div>"""
    body += worker_account_table(worker_summary)
    return report_page("Ay Sonu", body)


def report_page(title, body):
    return page(title, "<style>.report-content table{table-layout:auto;overflow:visible}.report-content th,.report-content td{text-align:center!important;overflow:visible;text-overflow:clip;word-break:normal;overflow-wrap:anywhere;white-space:normal;padding:11px 9px;line-height:1.5}.report-content td.right,.report-content th.right{white-space:nowrap}.report-content .table-wrap{overflow-x:auto}.report-content table th{min-width:85px}@media print{.nav,form,.btn{display:none!important}.report-content table{font-size:10px}.report-content th{display:table-cell}tr{break-inside:avoid}}</style><div class='report-content'>" + body + "</div>")


class ReportMoney(float):
    pass


def report_money(value):
    return ReportMoney(num(value))


class ReportWorkbook:
    """Small numeric XLSX report writer using the standard OpenXML format."""
    def __init__(self, path):
        self.path, self.data = path, []

    def writerow(self, values):
        self.data.append(list(values))

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if kind:
            return False
        from zipfile import ZipFile, ZIP_DEFLATED
        from xml.sax.saxutils import escape as xml_escape
        widths = [20, 26, 28, 26, 42, 19, 17, 20, 20, 22]
        def column(n):
            result = ''
            while n:
                n, remainder = divmod(n-1,26)
                result = chr(65+remainder)+result
            return result
        xml_rows, merges = [], []
        last_column = max(2,max((len(r) for r in self.data),default=2))
        for index, values in enumerate(self.data,1):
            section = len(values)==1 and isinstance(values[0],str)
            header = bool(values) and isinstance(values[0],str) and values[0] in ('TARİH','ÇALIŞAN','FİRMA') and len(values)>2 and all(isinstance(v,str) for v in values)
            total = bool(values) and values[0] in ('TOPLAM','GENEL TOPLAM')
            height = 30 if section or header else 25
            cells = []
            for j,item in enumerate(values,1):
                reference = f'{column(j)}{index}'
                style = 1 if section or header else (4 if total else 0)
                if isinstance(item,(int,float)):
                    style = (5 if total else 2) if isinstance(item,ReportMoney) else 3
                    cells.append(f'<c r="{reference}" s="{style}" t="n"><v>{float(item):.10g}</v></c>')
                else:
                    text = str(item or '')
                    if text.startswith(('=','+','-','@')):
                        pass  # inline strings are never evaluated as formulas
                    if not section:
                        height = max(height, 16*(1+len(text)//max(1,int(widths[min(j-1,9)])))+10)
                    cells.append(f'<c r="{reference}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{xml_escape(text)}</t></is></c>')
            if section:
                merges.append(f'<mergeCell ref="A{index}:{column(last_column)}{index}"/>')
            xml_rows.append(f'<row r="{index}" ht="{height}" customHeight="1">'+''.join(cells)+'</row>')
        ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
        styles = f'''<styleSheet xmlns="{ns}"><numFmts count="2"><numFmt numFmtId="164" formatCode='#,##0.00&quot; TL&quot;'/><numFmt numFmtId="165" formatCode='#,##0'/></numFmts><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FFDDEBF7"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/></border></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="6"><xf fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf fontId="1" fillId="2" borderId="0" xfId="0" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf><xf fontId="1" fillId="2" borderId="0" xfId="0" applyAlignment="1"><alignment horizontal="center" wrapText="1" vertical="center"/></xf><xf numFmtId="164" fontId="1" fillId="2" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>'''
        cols = ''.join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i,w in enumerate(widths,1))
        sheet = f'<worksheet xmlns="{ns}"><sheetViews><sheetView workbookViewId="0" showGridLines="0"/></sheetViews><sheetFormatPr defaultRowHeight="25"/><cols>{cols}</cols><sheetData>'+''.join(xml_rows)+'</sheetData>'
        if merges:
            sheet += f'<mergeCells count="{len(merges)}">'+''.join(merges)+'</mergeCells>'
        sheet += '<printOptions horizontalCentered="1"/><pageMargins left="0.25" right="0.25" top="0.4" bottom="0.4" header="0.2" footer="0.2"/><pageSetup paperSize="9" orientation="landscape" fitToWidth="1" fitToHeight="0"/></worksheet>'
        with ZipFile(self.path,'w',ZIP_DEFLATED) as archive:
            archive.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>')
            archive.writestr('_rels/.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
            archive.writestr('xl/workbook.xml',f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Rapor" sheetId="1" r:id="rId1"/></sheets></workbook>')
            archive.writestr('xl/_rels/workbook.xml.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
            archive.writestr('xl/styles.xml',styles)
            archive.writestr('xl/worksheets/sheet1.xml',sheet)



@app.get("/export-month")
def export_month(m: Optional[str] = None):
    m = m or this_month(); sm = month_summary(m); out = Path(f"katlama_rapor_{m}.xlsx")
    firm_data = firm_month_summary(m)
    worker_data = worker_month_detail(m)
    worker_summary_data = worker_month_summary_rows(m)
    firm_daily_data = firm_month_detail(m)
    with ReportWorkbook(out) as wr:
        wr.writerow(["Ay", m]); wr.writerow(["Firma Teslim Adet", int(num(sm["qty"]))]); wr.writerow(["Firma Hak Ediş", report_money(sm['revenue'])]); wr.writerow(["İşçilik Net Kalan", report_money(sm['labor'])]); wr.writerow(["Masraflar", report_money(sm['expense'])]); wr.writerow(["Net Kazanç", report_money(sm['net'])]); wr.writerow([])
        wr.writerow(["FİRMA BAZLI AYLIK KÂR ÖZETİ"])
        wr.writerow(["FİRMA","TESLİM ADET","FİRMA HAKEDİŞİ","ÇALIŞAN ÜCRETİ","SİZE KALAN BRÜT KÂR"])
        for r in firm_data: wr.writerow([r['firm_name'],int(num(r['delivered_qty'])),report_money(num(r['revenue'])),report_money(num(r['labor'])),report_money(num(r['profit']))])
        wr.writerow([])
        wr.writerow(["ÇALIŞAN BAZLI AYLIK HESAP ÖZETİ"])
        wr.writerow(["ÇALIŞAN","TOPLAM HAKEDİŞ","AVANS","ÖDEME","KALAN BAKİYE"])
        for r in worker_summary_data: wr.writerow([r['worker'],report_money(num(r['earned'])),report_money(num(r['advance'])),report_money(num(r['paid'])),report_money(num(r['balance']))])
        wr.writerow([])
        wr.writerow(["ÇALIŞAN BAZLI GÜN GÜN AYLIK DÖKÜM"])
        wr.writerow(["TARİH","ÇALIŞAN","FİRMA","ÜRÜN","YAPILAN İŞ","ADET / PAKET","PAKET İÇİ","ÜRÜN ADEDİ","BİRİM ÜCRET","HAKEDİŞ"])
        for r in worker_data: wr.writerow([display_date(r['work_date']),r['worker'],r['firm_name'],r['product'],r['work_type'] or r['product'],int(num(r['qty'])),int(num(r['package_size'])) if int(num(r['package_size']))>1 else "",int(num(r['product_qty'])),report_money(num(r['worker_price'])),report_money(num(r['earned']))])
        wr.writerow([])
        wr.writerow(["FİRMA BAZLI GÜN GÜN AYLIK DÖKÜM"])
        wr.writerow(["TARİH","FİRMA","ÜRÜN","TESLİM ADET","BİRİM FİYAT","FİRMA HAKEDİŞİ"])
        for r in firm_daily_data: wr.writerow([display_date(r['deliv_date']),r['firm_name'],r['product'],int(num(r['qty'])),report_money(num(r['firm_price'])),report_money(num(r['amount']))])
    return FileResponse(out, filename=out.name)


@app.get("/month/workers", response_class=HTMLResponse)
def worker_month_report(m: Optional[str] = None, worker_id: Optional[int] = None):
    m = m or this_month()
    worker_id = worker_id or None
    summary = worker_month_summary_rows(m, worker_id)
    detail = worker_month_detail(m, worker_id)
    worker_options = "<option value='0'>Tüm çalışanlar</option>"
    for worker in rows("SELECT id,name FROM workers ORDER BY name,id"):
        selected = " selected" if worker["id"] == worker_id else ""
        worker_options += f"<option value='{worker['id']}'{selected}>{escape(worker['name'])}</option>"
    total_earned = sum(num(r["earned"]) for r in summary)
    total_advance = sum(num(r["advance"]) for r in summary)
    total_paid = sum(num(r["paid"]) for r in summary)
    total_balance = sum(num(r["balance"]) for r in summary)
    summary_trs = "".join([f"<tr><td>{escape(str(r['worker'] or ""))}</td><td class='right'>{money(r['earned'])}</td><td class='right'>{money(r['advance'])}</td><td class='right'>{money(r['paid'])}</td><td class='right'>{money(r['balance'])}</td></tr>" for r in summary]) or "<tr><td colspan='5' class='center small'>Bu ay çalışan hesabı yok.</td></tr>"
    detail_trs = "".join([f"<tr><td>{display_date(r['work_date'])}</td><td>{escape(str(r['worker'] or ""))}</td><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td>{escape(str(r['work_type'] or r['product'] or ''))}</td><td class='right'>{int(num(r['qty']))}</td><td class='right'>{int(num(r['package_size'])) if int(num(r['package_size']))>1 else '-'}</td><td class='right'>{int(num(r['product_qty']))}</td><td class='right'>{money(r['worker_price'])}</td><td class='right'>{money(r['earned'])}</td></tr>" for r in detail]) or "<tr><td colspan='10' class='center small'>Bu ay iş kaydı yok.</td></tr>"
    body = f"""<div class='card'><form method='get'><label>Ay seç: YYYY-AA</label><input name='m' value='{m}' style='max-width:180px;display:inline-block'> <label for='report-worker'>Çalışan seç</label><select id='report-worker' name='worker_id' style='max-width:280px;display:inline-block'>{worker_options}</select> <button class='btn green'>Göster</button> <a class='btn yellow' href='/export-workers?m={m}&amp;worker_id={worker_id or 0}'>Çalışan Raporunu İndir</a> <a class='btn gray' href='/month?m={m}'>Ay Sonuna Dön</a></form></div><div class='kpis'><div class='kpi'><span>Toplam Hakediş</span><b>{money(total_earned)}</b></div><div class='kpi'><span>Bu Ayki Avans</span><b>{money(total_advance)}</b></div><div class='kpi'><span>Bu Ayki Ödeme</span><b>{money(total_paid)}</b></div><div class='kpi'><span>Toplam Kalan</span><b>{money(total_balance)}</b></div></div><div class='card'><h2>Çalışan Aylık Hesap Toplamları</h2><table><tr><th>ÇALIŞAN</th><th class='right'>HAKEDİŞ</th><th class='right'>AVANS</th><th class='right'>ÖDEME</th><th class='right'>KALAN</th></tr>{summary_trs}<tr><th>GENEL TOPLAM</th><th class='right'>{money(total_earned)}</th><th class='right'>{money(total_advance)}</th><th class='right'>{money(total_paid)}</th><th class='right'>{money(total_balance)}</th></tr></table></div><div class='card'><h2>Gün Gün Yapılan İşler</h2><div class='table-wrap'><table><tr><th>TARİH</th><th>ÇALIŞAN</th><th>FİRMA</th><th>ÜRÜN</th><th>YAPILAN İŞ</th><th class='right'>ADET/PAKET</th><th class='right'>PAKET İÇİ</th><th class='right'>ÜRÜN ADEDİ</th><th class='right'>BİRİM TL</th><th class='right'>TOPLAM TL</th></tr>{detail_trs}</table></div></div>"""
    body += worker_account_table(summary)
    return report_page("Çalışan Aylık Raporu", body)


@app.get("/month/firms", response_class=HTMLResponse)
def firm_month_report(m: Optional[str] = None, firm_id: Optional[int] = None):
    firm_id = firm_id or None
    selected_firm = one("SELECT name FROM firms WHERE id=%s", (firm_id,)) if firm_id else None
    firm_title = selected_firm["name"] if selected_firm else ("Firma bulunamadı" if firm_id else "Tüm Firmalar")
    m = m or this_month()
    summary = firm_month_summary(m, firm_id)
    detail = firm_month_detail(m, firm_id)
    firm_options = "<option value='0'>Tüm firmalar</option>"
    for firm in rows("SELECT id,name FROM firms WHERE active=1 ORDER BY name,id"):
        selected = " selected" if firm["id"] == firm_id else ""
        firm_options += f"<option value='{firm['id']}'{selected}>{escape(firm['name'])}</option>"
    accounts = firm_account_summary(m, firm_id)
    opening_balance = sum(num(r["opening"]) for r in accounts)
    collected_total = sum(num(r["collected"]) for r in accounts)
    advance_total = sum(num(r["advance"]) for r in accounts)
    closing_balance = sum(num(r["balance"]) for r in accounts)
    total_qty = sum(num(r["delivered_qty"]) for r in summary)
    total_revenue = sum(num(r["revenue"]) for r in summary)
    total_labor = sum(num(r["labor"]) for r in summary)
    total_profit = sum(num(r["profit"]) for r in summary)
    summary_trs = "".join([f"<tr><td>{escape(str(r['firm_name'] or ""))}</td><td class='right'>{int(num(r['delivered_qty']))}</td><td class='right'>{money(r['revenue'])}</td><td class='right'>{money(r['labor'])}</td><td class='right'>{money(r['profit'])}</td></tr>" for r in summary]) or "<tr><td colspan='5' class='center small'>Bu ay firma hesabı yok.</td></tr>"
    detail_trs = "".join([f"<tr><td>{display_date(r['deliv_date'])}</td><td>{escape(str(r['firm_name'] or ""))}</td><td>{escape(str(r['product'] or ""))}</td><td class='right'>{int(num(r['qty']))}</td><td class='right'>{money(r['firm_price'])}</td><td class='right'>{money(r['amount'])}</td></tr>" for r in detail]) or "<tr><td colspan='6' class='center small'>Bu ay firma teslimi yok.</td></tr>"
    body = f"""<div class='card'><h2>{escape(firm_title)}</h2><p>Firma Aylık Raporu — {escape(m)}</p></div><div class='card'><form method='get'><label>Ay seç: YYYY-AA</label><input name='m' value='{m}' style='max-width:180px;display:inline-block'> <label for='report-firm'>Firma seç</label><select id='report-firm' name='firm_id' style='max-width:280px;display:inline-block'>{firm_options}</select> <button class='btn green'>Göster</button> <a class='btn yellow' href='/export-firms?m={m}&amp;firm_id={firm_id or 0}'>Firma Raporunu İndir</a> <a class='btn gray' href='/month?m={m}'>Ay Sonuna Dön</a></form></div><div class='kpis'><div class='kpi'><span>Toplam Teslim Adedi</span><b>{int(total_qty)}</b></div><div class='kpi'><span>Bu Ayki Firma Hakedişi</span><b>{money(total_revenue)}</b></div><div class='kpi'><span>Çalışan Ücretleri</span><b>{money(total_labor)}</b></div><div class='kpi'><span>Brüt Kâr</span><b>{money(total_profit)}</b></div><div class='kpi'><span>Önceki Aydan Devir</span><b>{money(opening_balance)}</b></div><div class='kpi'><span>Bu Ay Alınan Ödeme</span><b>{money(collected_total)}</b></div><div class='kpi'><span>Bu Ay Alınan Avans</span><b>{money(advance_total)}</b></div><div class='kpi'><span>Kalan Alacak / Sonraki Aya Devir</span><b>{money(closing_balance)}</b></div></div><div class='notice'>Kalan alacak = Önceki aydan devir + Bu ayki hakediş − Alınan ödeme − Alınan avans. Bu kalan, sonraki ayın devrine otomatik geçer.</div><div class='card'><h2>Firma Aylık Hesap Toplamları</h2><table><tr><th>FİRMA</th><th class='right'>TESLİM ADET</th><th class='right'>FİRMA HAKEDİŞİ</th><th class='right'>ÇALIŞAN ÜCRETİ</th><th class='right'>BRÜT KÂR</th></tr>{summary_trs}<tr><th>GENEL TOPLAM</th><th class='right'>{int(total_qty)}</th><th class='right'>{money(total_revenue)}</th><th class='right'>{money(total_labor)}</th><th class='right'>{money(total_profit)}</th></tr></table></div><div class='card'><h2>Gün Gün Firmaya Teslim Edilen İşler</h2><div class='table-wrap'><table><tr><th>TARİH</th><th>FİRMA</th><th>ÜRÜN</th><th class='right'>ADET</th><th class='right'>BİRİM TL</th><th class='right'>TOPLAM TL</th></tr>{detail_trs}</table></div></div>"""
    body += firm_account_table(accounts)
    body += firm_receipt_table(firm_receipt_detail(m, firm_id))
    return report_page("Firma Aylık Raporu", body)


@app.get("/export-workers")
def export_workers(m: Optional[str] = None, worker_id: Optional[int] = None):
    worker_id = worker_id or None
    m = m or this_month(); out = Path(f"calisan_aylik_rapor_{m}_{worker_id or 'tumu'}.xlsx")
    summary = worker_month_summary_rows(m, worker_id); detail = worker_month_detail(m, worker_id)
    with ReportWorkbook(out) as wr:
        wr.writerow(["ÇALIŞAN AYLIK HESAP TOPLAMLARI",m])
        wr.writerow(["ÇALIŞAN","ÖNCEKİ AYDAN DEVİR","HAKEDİŞ","AVANS","ÖDEME","KALAN"])
        for r in summary: wr.writerow([r['worker'],report_money(r['opening']),report_money(num(r['earned'])),report_money(num(r['advance'])),report_money(num(r['paid'])),report_money(num(r['balance']))])
        wr.writerow(["GENEL TOPLAM",report_money(sum(num(r['opening']) for r in summary)),report_money(sum(num(r['earned']) for r in summary)),report_money(sum(num(r['advance']) for r in summary)),report_money(sum(num(r['paid']) for r in summary)),report_money(sum(num(r['balance']) for r in summary))])
        wr.writerow([]); wr.writerow(["GÜN GÜN YAPILAN İŞLER"])
        wr.writerow(["TARİH","ÇALIŞAN","FİRMA","ÜRÜN","YAPILAN İŞ","ADET/PAKET","PAKET İÇİ","ÜRÜN ADEDİ","BİRİM TL","TOPLAM TL"])
        for r in detail: wr.writerow([display_date(r['work_date']),r['worker'],r['firm_name'],r['product'],r['work_type'] or r['product'],int(num(r['qty'])),int(num(r['package_size'])) if int(num(r['package_size']))>1 else "",int(num(r['product_qty'])),report_money(num(r['worker_price'])),report_money(num(r['earned']))])
    return FileResponse(out,filename=out.name)


@app.get("/export-firms")
def export_firms(m: Optional[str] = None, firm_id: Optional[int] = None):
    firm_id = firm_id or None
    selected_firm = one("SELECT name FROM firms WHERE id=%s", (firm_id,)) if firm_id else None
    firm_title = selected_firm["name"] if selected_firm else ("Firma bulunamadı" if firm_id else "Tüm Firmalar")
    m = m or this_month(); out = Path(f"firma_aylik_rapor_{m}_{firm_id or 'tumu'}.xlsx")
    summary = firm_month_summary(m, firm_id); detail = firm_month_detail(m, firm_id)
    with ReportWorkbook(out) as wr:
        wr.writerow(["FİRMA", firm_title])
        wr.writerow(["AY", m])
        wr.writerow([])
        wr.writerow(["FİRMA AYLIK HESAP TOPLAMLARI",m])
        wr.writerow(["FİRMA","TESLİM ADET","FİRMA HAKEDİŞİ","ÇALIŞAN ÜCRETİ","BRÜT KÂR"])
        for r in summary: wr.writerow([r['firm_name'],int(num(r['delivered_qty'])),report_money(num(r['revenue'])),report_money(num(r['labor'])),report_money(num(r['profit']))])
        wr.writerow(["GENEL TOPLAM",int(sum(num(r['delivered_qty']) for r in summary)),report_money(sum(num(r['revenue']) for r in summary)),report_money(sum(num(r['labor']) for r in summary)),report_money(sum(num(r['profit']) for r in summary))])
        wr.writerow([]); wr.writerow(["GÜN GÜN FİRMAYA TESLİM EDİLEN İŞLER"])
        wr.writerow(["TARİH","FİRMA","ÜRÜN","ADET","BİRİM TL","TOPLAM TL"])
        for r in detail: wr.writerow([display_date(r['deliv_date']),r['firm_name'],r['product'],int(num(r['qty'])),report_money(num(r['firm_price'])),report_money(num(r['amount']))])
        wr.writerow([])
        wr.writerow(['FİRMA ALACAK HESABI'])
        wr.writerow(['FİRMA','ÖNCEKİ DÖNEMDEN DEVİR','HAKEDİŞ','TAHSİLAT','ALINAN AVANS','KALAN ALACAK / SONRAKİ AYA DEVİR'])
        accounts = firm_account_summary(m, firm_id)
        for r in accounts:
            wr.writerow([r['firm_name']] + [report_money(r[k]) for k in ('opening','earned','collected','advance','balance')])
        wr.writerow(['TOPLAM'] + [report_money(sum(num(r[k]) for r in accounts)) for k in ('opening','earned','collected','advance','balance')])
        wr.writerow([])
        wr.writerow(['TARİH','FİRMA','İŞLEM','TUTAR','AÇIKLAMA'])
        for r in firm_receipt_detail(m, firm_id):
            wr.writerow([display_date(r['receipt_date']),r['firm_name'],'Alınan Avans' if r['kind']=='advance' else 'Tahsilat',report_money(r['amount']),r['note'] or ''])
    return FileResponse(out,filename=out.name)


# Production control: existing entries are approved by default (no historical
# balance change). New phone submissions explicitly enter the pending state.
def initialize_production_control(cur):
    cur.execute("""
        ALTER TABLE entries ADD COLUMN IF NOT EXISTS approval_status TEXT NOT NULL DEFAULT 'approved'
            CHECK (approval_status IN ('approved','pending','rejected'));
        ALTER TABLE entries ADD COLUMN IF NOT EXISTS approval_revision BIGINT NOT NULL DEFAULT 0;
        ALTER TABLE entries ADD COLUMN IF NOT EXISTS approval_note TEXT NOT NULL DEFAULT '';
        CREATE INDEX IF NOT EXISTS entries_approval_date_idx ON entries(approval_status,work_date);
        CREATE OR REPLACE VIEW approved_entries AS SELECT * FROM entries WHERE approval_status='approved';
    """)


def approval_label(status):
    return {'approved':'Onaylı','pending':'Onay bekliyor','rejected':'İade edildi'}.get(status, status)


def production_period(anchor, period):
    d = date.fromisoformat(normalize_date(anchor or today()))
    if period == 'day':
        start, end = d, d + timedelta(days=1)
    elif period == 'week':
        start = d - timedelta(days=d.weekday())
        end = start + timedelta(days=7)
    elif period == 'month':
        start = d.replace(day=1)
        end = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    else:
        raise HTTPException(400, 'Geçersiz dönem.')
    return start.isoformat(), end.isoformat()


def quantity_text(n):
    return f'{int(n):,}'.replace(',', '.')


def production_stats(records):
    """Compare like with like: same date, firm, product, operation, unit/pack size.
    Each worker's daily total is compared with the median of other workers.
    Returns alerts only, never evidence of fraud or automatic pay deductions.
    """
    totals, daily, people = defaultdict(int), defaultdict(dict), defaultdict(dict)
    for r in records:
        if r['approval_status'] == 'rejected':
            continue
        key = (r['firm_id_snapshot'], r['product_id'], r['work_type_id'], r['unit'], r['package_size'])
        label = (r['firm_name'], r['product_name'], r['work_name'], r['unit'], r['package_size'])
        totals[label] += r['qty']
        k = (r['work_date'], key)
        worker = daily[k].setdefault(r['worker_id'], {'qty':0,'rows':[]})
        worker['qty'] += r['qty']
        worker['rows'].append(r)
        group = people.setdefault((label, r['worker_id'], r['worker_name']), {'qty':0,'days':set()})
        group['qty'] += r['qty']
        group['days'].add(r['work_date'])
    alerts = []
    for (_, _key), workers in daily.items():
        for wid, current in workers.items():
            others = [v['qty'] for other, v in workers.items() if other != wid]
            # At least two peers; within the same work/day only.
            base = median(others) if len(others) >= 2 else 0
            r = current['rows'][0]
            if base > 0 and (current['qty'] > base*1.5 or current['qty'] < base*0.5):
                pct = round((current['qty']/base-1)*100)
                alerts.append((r, current['qty'], f'Aynı gün ve işte diğer çalışanların medyanı {quantity_text(base)}; fark %{pct:+d}.'))
            if len(current['rows']) > 1:
                alerts.append((r, current['qty'], f'Aynı gün ve işte {len(current["rows"])} kayıt var; mükerrer olabilir.'))
    return totals, people, alerts


def production_comparison(records, deliveries, configured_stages=()):
    """Units are never added across operations for true product counts.
    Package size 1 for a package job means the inner count was unspecified.
    """
    main, stages, delivered, labels = {}, {}, defaultdict(int), {}
    for r in records:
        if r['approval_status'] == 'rejected':
            continue
        k = (r['firm_id_snapshot'], r['product_id'])
        labels[k] = (r['firm_name'], r['product_name'])
        value = None if r['unit']=='paket' and r['package_size']<=1 else r['qty']*r['package_size']
        if r['counts_product']:
            old = main.get(k,0)
            main[k] = None if old is None or value is None else old+value
        else:
            sk = (k,r['work_type_id'],r['work_name'])
            old = stages.get(sk,0)
            stages[sk] = None if old is None or value is None else old+value
    for r in deliveries:
        k = (r['firm_id_snapshot'],r['product_id'])
        labels[k] = (r['firm_name'],r['product_name'])
        delivered[k] += r['qty']
    for r in configured_stages:
        for k in list(labels):
            if k[1]==r['product_id'] and k in main:
                stages.setdefault((k,r['id'],r['name']),0)
    result = []
    for k,label in sorted(labels.items(), key=lambda item:item[1]):
        result.append((*label,'Firma teslimi',main.get(k),delivered.get(k,0)))
        for (product_key,_,name),value in sorted(stages.items(),key=lambda item:item[0][2]):
            if product_key == k:
                result.append((*label,name,main.get(k),value))
    return result


def production_records(start, end, firm_id=None):
    return rows("""
        SELECT e.*,w.name worker_name,p.name product_name,f.name firm_name,
               COALESCE(wt.name,p.name) work_name,
               COALESCE(wt.counts_product,0) counts_product,
               CASE WHEN wt.pay_basis='package' OR e.package_size>1 THEN 'paket' ELSE 'adet' END unit
        FROM entries e JOIN workers w ON w.id=e.worker_id
        JOIN products p ON p.id=e.product_id JOIN firms f ON f.id=e.firm_id_snapshot
        LEFT JOIN work_types wt ON wt.id=e.work_type_id
        WHERE e.work_date >= %s AND e.work_date < %s AND (%s IS NULL OR e.firm_id_snapshot=%s)
        ORDER BY e.work_date DESC,e.id DESC
    """,(start,end,firm_id,firm_id))


def control_table(headers, data):
    body = ''.join('<tr>'+''.join(f'<td>{cell}</td>' for cell in line)+'</tr>' for line in data)
    body = body or f'<tr><td colspan="{len(headers)}" class="center small">Kayıt yok.</td></tr>'
    return '<div class="table-wrap"><table style="min-width:680px"><tr>'+''.join(f'<th>{escape(h)}</th>' for h in headers)+'</tr>'+body+'</table></div>'


def control_job_label(label):
    firm, product, work, unit, pack = label
    unit_label = f"{pack}'li paket" if unit=='paket' and pack>1 else ('paket (iç adet belirsiz)' if unit=='paket' else 'adet')
    return [escape(firm),escape(product),escape(work),escape(unit_label)]


@app.get('/production-control', response_class=HTMLResponse)
def production_control(day: Optional[str]=None, period: str='day', firm_id: Optional[int]=None,
                       worker_id: Optional[int]=None, message: Optional[str]=None):
    day = normalize_date(day or today())
    start,end = production_period(day,period)
    firms = rows('SELECT id,name FROM firms ORDER BY name')
    workers_list = rows('SELECT id,name FROM workers ORDER BY name')
    def opts(items, selected):
        return '<option value="0">Tümü</option>'+''.join(f'<option value="{r["id"]}" {"selected" if r["id"]==selected else ""}>{escape(r["name"])}</option>' for r in items)
    firm_id,worker_id=firm_id or None,worker_id or None
    records=production_records(start,end,firm_id)
    selected=[r for r in records if worker_id is None or r['worker_id']==worker_id]
    # Alerts use everyone as peers, even when a single employee is selected.
    _,_,all_alerts=production_stats(records)
    totals,people,_=production_stats(selected)
    alerts=[a for a in all_alerts if worker_id is None or a[0]['worker_id']==worker_id]
    deliveries=rows("""SELECT d.firm_id_snapshot,d.product_id,f.name firm_name,p.name product_name,SUM(d.firm_qty) qty
        FROM deliveries d JOIN firms f ON f.id=d.firm_id_snapshot JOIN products p ON p.id=d.product_id
        WHERE d.deliv_date >= %s AND d.deliv_date < %s AND (%s IS NULL OR d.firm_id_snapshot=%s)
        GROUP BY d.firm_id_snapshot,d.product_id,f.name,p.name""",(start,end,firm_id,firm_id))
    configured=rows("SELECT id,product_id,name FROM work_types WHERE counts_product=0 AND active=1")
    comparison=production_comparison(records,deliveries,configured)
    query=f'day={day}&period={period}&firm_id={firm_id or 0}&worker_id={worker_id or 0}'
    def return_fields(r):
        return f'<input type="hidden" name="revision" value="{r["approval_revision"]}"><input type="hidden" name="day" value="{day}"><input type="hidden" name="period" value="{period}"><input type="hidden" name="firm_id" value="{firm_id or 0}"><input type="hidden" name="worker_id" value="{worker_id or 0}">'
    def actions(r):
        if r['approval_status']=='approved':
            return f'<a class="btn yellow" href="/edit-entry/{r["id"]}">Düzelt</a>'
        if r['approval_status']=='rejected':
            return f'<a class="btn yellow" href="/edit-entry/{r["id"]}">Düzelt</a><form method="post" action="/production-control/{r["id"]}/review">{return_fields(r)}<button class="btn green" name="decision" value="approved">Onayla</button></form>'
        return (f'<a class="btn yellow" href="/edit-entry/{r["id"]}">Düzelt</a>'
                f'<form method="post" action="/production-control/{r["id"]}/review">{return_fields(r)}'
                '<label>İade açıklaması (iade için gerekli)</label><input name="note" maxlength="300"><button class="btn green" name="decision" value="approved">Onayla</button> '
                '<button class="btn red" name="decision" value="rejected">İade et</button></form>')
    approved=sum(r['qty']*r['worker_price'] for r in selected if r['approval_status']=='approved')
    pending=sum(r['qty']*r['worker_price'] for r in selected if r['approval_status']=='pending')
    pieces=sum(r['qty'] for r in selected if r['approval_status']!='rejected' and r['unit']=='adet')
    packages=sum(r['qty'] for r in selected if r['approval_status']!='rejected' and r['unit']=='paket')
    pending_count=sum(r['approval_status']=='pending' for r in selected)
    oldest=one("SELECT COUNT(*) AS n,MIN(work_date) AS first FROM entries WHERE approval_status='pending'")
    period_options=''.join(f'<option value="{k}" {"selected" if k==period else ""}>{v}</option>' for k,v in [('day','Günlük'),('week','Haftalık (Pzt–Paz)'),('month','Aylık')])
    body=f"""<div class="card"><h2>Üretim ve Çalışan Kontrolü</h2>
      <form method="get" action="/production-control"><div class="grid"><div><label>Dönem</label><select name="period">{period_options}</select></div><div><label>Tarih</label><input type="date" name="day" value="{day}" required></div><div><label>Firma</label><select name="firm_id">{opts(firms,firm_id)}</select></div><div><label>Çalışan</label><select name="worker_id">{opts(workers_list,worker_id)}</select></div><div><label>&nbsp;</label><button class="btn cyan">Göster</button></div></div></form>
      <p>{display_date(start)} – {display_date((date.fromisoformat(end)-timedelta(days=1)).isoformat())}</p>
      <p class="small">Adet ve paket ayrı sayılır; farklı işlemlerin toplamı benzersiz ürün adedi değildir. İade edilen kayıtlar üretim toplamından çıkarılır.</p></div>"""
    if message: body+=f'<div class="notice">{escape(message)}</div>'
    if oldest and oldest['n']:
        body+=f'<div class="notice">Tüm tarihlerde {quantity_text(oldest["n"])} kayıt onay bekliyor. En eski: <a class="btn cyan" href="/production-control?day={oldest["first"]}&amp;period=day">{display_date(oldest["first"])}</a></div>'
    body+='<div class="card"><div class="kpis">'+''.join(f'<div class="kpi"><span>{label}</span><b>{value}</b></div>' for label,value in [('Bildirilen işlem adedi',quantity_text(pieces)),('Bildirilen paket',quantity_text(packages)),('Onaylı hakediş',money(approved)),('Bekleyen hakediş',money(pending)),('Bekleyen kayıt',quantity_text(pending_count))])+'</div></div>'
    rank=[[*control_job_label(k),quantity_text(v)] for k,v in sorted(totals.items(),key=lambda i:(i[0][3],-i[1],i[0]))]
    daily_totals=defaultdict(lambda:[0,0,0,0])
    for r in selected:
        if r['approval_status']=='rejected': continue
        acc=daily_totals[r['work_date']]
        acc[0 if r['unit']=='adet' else 1]+=r['qty']
        acc[2 if r['approval_status']=='approved' else 3]+=r['qty']*r['worker_price']
    body+='<div class="card"><h2>Gün gün üretim</h2>'+control_table(['Tarih','İşlem adedi','Paket','Onaylı hakediş','Bekleyen hakediş'],[[display_date(d),quantity_text(x[0]),quantity_text(x[1]),money(x[2]),money(x[3])] for d,x in sorted(daily_totals.items(),reverse=True)])+'</div>'
    body+='<div class="card"><h2>En çok yapılan işler</h2><p class="small">Adet ve paket kendi biriminde yüksekten düşüğe sıralanır.</p>'+control_table(['Firma','Ürün','İş','Birim','Miktar'],rank)+'</div>'
    perf=[[*control_job_label(k[0]),escape(k[2]),quantity_text(v['qty']),str(len(v['days'])),f"{v['qty']/len(v['days']):.1f}"] for k,v in sorted(people.items(),key=lambda i:(i[0][0],-i[1]['qty'],i[0][2]))]
    product_rank=defaultdict(int)
    unknown_products=set()
    for r in selected:
        if r['approval_status']=='rejected' or not r['counts_product']: continue
        k=(r['firm_name'],r['product_name'])
        if r['unit']=='paket' and r['package_size']<=1: unknown_products.add(k)
        else: product_rank[k]+=r['qty']*r['package_size']
    product_lines=[[escape(k[0]),escape(k[1]),quantity_text(v)] for k,v in sorted(product_rank.items(),key=lambda x:-x[1]) if k not in unknown_products]
    product_lines.extend([escape(k[0]),escape(k[1]),'İç adet belirsiz'] for k in sorted(unknown_products))
    body+='<div class="card"><h2>Ürün sıralaması (ana iş)</h2>'+control_table(['Firma','Ürün','Bildirilen ürün adedi'],product_lines)+'</div>'
    body+='<div class="card"><h2>Çalışan performansı (aynı iş ve birim)</h2>'+control_table(['Firma','Ürün','İş','Birim','Çalışan','Toplam','Kayıtlı gün','Günlük ort.'],perf)+'</div>'
    body+='<div class="card"><h2>Kontrol uyarıları</h2><p class="small">Aynı gün, aynı iş, aynı birim ve paket boyutunda en az iki diğer çalışan varsa medyana göre %50 üzeri/altı fark uyarıdır. Çalışma süresi ve iş zorluğu bilinmediğinden bu uyarı hata veya hile kanıtı değildir.</p>'+control_table(['Tarih','Çalışan','Firma / Ürün / İş','Günlük miktar','Uyarı'],[[display_date(r['work_date']),escape(r['worker_name']),escape(f"{r['firm_name']} / {r['product_name']} / {r['work_name']}"),quantity_text(q),escape(reason)] for r,q,reason in alerts])+'</div>'
    cmp=[]
    for firm,product,stage,main,actual in comparison:
        diff=actual-main if main is not None and actual is not None else None
        cmp.append([escape(firm),escape(product),escape(stage),quantity_text(main) if main is not None else 'Belirsiz',quantity_text(actual) if actual is not None else 'Belirsiz',f'<span class="{diff_class(diff)}">{diff:+d}</span>' if diff is not None else 'Karşılaştırılamaz'])
    body+='<div class="card"><h2>Firma bazında adet karşılaştırması</h2><p class="small">Tüm çalışanlar, seçilen firma ve dönem: bildirilen (onaylı + bekleyen) ana iş ile diğer işlemler ve teslim adedi karşılaştırılır. Farklar stok, farklı teslim tarihi veya farklı işlem gereksiniminden kaynaklanabilir. Paket içi adet belirtilmemişse karşılaştırma belirsizdir.</p>'+control_table(['Firma','Ürün','Karşılaştırma','Ana iş ürün adedi','Diğer adet','Fark (diğer − ana)'],cmp)+'</div>'
    details=[]
    for r in sorted(selected,key=lambda r:(r['approval_status']!='pending',-r['id'])):
        details.append([f'#{r["id"]}<br>{display_date(r["work_date"])}',escape(r['worker_name']),escape(f'{r["firm_name"]} / {r["product_name"]} / {r["work_name"]}'),quantity_text(r['qty'])+' '+escape(r['unit']),money(r['qty']*r['worker_price']),escape(approval_label(r['approval_status']))+'<br>'+escape(r['approval_note'] or ''),actions(r)])
    body+='<div class="card"><h2>Kayıtlar ve yönetici onayı</h2><p class="small">Bekleyen kayıtlar ödeme, avans bakiyesi ve kâr hesabına dahil değildir. İade edilen kayıt çalışan tarafından düzeltilebilir.</p>'+control_table(['Kayıt','Çalışan','İş','Miktar','Kayıt tutarı','Durum','İşlem'],details)+'</div>'
    logs=rows("SELECT * FROM audit_log WHERE table_name='entries' ORDER BY id DESC LIMIT 200")
    histories=[]
    for log in logs:
        a,b=log['before_data'] or {},log['after_data'] or {}
        changes={key:{'önce':a.get(key),'sonra':b.get(key)} for key in ('work_date','worker_id','product_id','work_type_id','qty','package_size','worker_price','approval_status','approval_note','note') if a.get(key)!=b.get(key)}
        histories.append([escape(str(log['occurred_at'])),escape(log['actor']),f'#{log["row_id"]}',escape({'INSERT':'Eklendi','UPDATE':'Değişti','DELETE':'Silindi'}.get(log['operation'],log['operation'])),f'<details><summary>Ayrıntı</summary><pre style="white-space:pre-wrap">{escape(json.dumps(changes,ensure_ascii=False,default=str))}</pre></details>'])
    body+='<div class="card"><h2>Değişiklik geçmişi (tüm üretim kayıtları, son 200)</h2>'+control_table(['Zaman','Kim','Kayıt','İşlem','Önce / sonra'],histories)+'</div>'
    return page('Üretim ve Çalışan Kontrolü',body)


@app.post('/production-control/{eid}/review')
def production_review(eid: int, decision: str=Form(...), revision: int=Form(...), note: str=Form(''),
                      day: str=Form(...), period: str=Form('day'), firm_id: int=Form(0), worker_id: int=Form(0)):
    day=normalize_date(day)
    production_period(day,period)
    note=note.strip()
    if decision not in ('approved','rejected') or len(note)>300 or (decision=='rejected' and not note):
        raise HTTPException(400,'İade açıklaması gerekli; en fazla 300 karakter.')
    # Atomic conditional update ensures no duplicate approval or approval of a stale record.
    changed=exec_db("""UPDATE entries SET approval_status=%s,approval_note=%s,approval_revision=approval_revision+1
        WHERE id=%s AND approval_revision=%s AND approval_status IN ('pending','rejected')
        AND approval_status<>%s RETURNING id""",(decision,note,eid,revision,decision))
    msg='Kayıt onaylandı.' if changed and decision=='approved' else 'Kayıt çalışana iade edildi.' if changed else 'Kayıt değişmiş veya zaten işlenmiş. Sayfayı yenileyin.'
    return RedirectResponse(f'/production-control?day={day}&period={period}&firm_id={firm_id}&worker_id={worker_id}&message='+quote(msg),status_code=303)



if __name__ == "__main__":
    init_db()
    print("="*70); print("KATLAMA ATÖLYESİ PROFESYONEL SİSTEM BAŞLADI"); print(f"Yönetim paneli: http://127.0.0.1:{PORT}/dashboard"); print(f"Aynı Wi-Fi telefon: http://{local_ip()}:{PORT}"); print("="*70)
    uvicorn.run(app, host="0.0.0.0", port=PORT)





