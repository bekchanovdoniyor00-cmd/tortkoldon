"""Additive used-wheat journal under the existing NOV 2026 READ-ONLY month-close UI.

NO mutation of production/ROP/sales/purchases/finances. Never closes a month.
A signed one-time operation is required, plus existing Flask CSRF protection.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo
import secrets
import sqlite3

from flask import abort, flash, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

MONTH = '2026-11'
START = date(2026, 11, 1)
END = date(2026, 11, 30)
TABLE = 'dc_month_wheat_usage'
SQL_CREATE = '''CREATE TABLE dc_month_wheat_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    use_date TEXT NOT NULL CHECK (length(use_date)=10),
    grams INTEGER NOT NULL CHECK (grams>0),
    document_ref TEXT NOT NULL CHECK (length(document_ref)>=3 AND length(document_ref)<=200),
    note TEXT NOT NULL DEFAULT '',
    actor_user_id INTEGER NOT NULL,
    operation_token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(actor_user_id) REFERENCES users(id)
)'''


def business_date(value):
    text = str(value or '').strip()
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d.%m.%Y'):
        try:
            d = datetime.strptime(text, fmt).date()
            if d.strftime(fmt) == text:
                return d
        except ValueError:
            pass
    raise ValueError('Sana noto‘g‘ri.')


def grams(value):
    try:
        raw = str(value or '').strip()
        if len(raw) > 25:
            raise ValueError('Miqdor juda katta.')
        amount = Decimal(raw)
        val = amount * 1000
        if not amount.is_finite() or amount <= 0 or val != val.to_integral_value():
            raise ValueError('Miqdorni 0.001 kg aniqlikda kiriting.')
        num = int(val)
        if num > 10**12:
            raise ValueError('Miqdor juda katta.')
        return num
    except (InvalidOperation, TypeError, OverflowError) as exc:
        raise ValueError('Miqdor noto‘g‘ri.') from exc


def kg(value):
    return str((Decimal(int(value)) / Decimal(1000)).quantize(Decimal('0.001')))


def connect(path, *, readonly):
    if not Path(path).is_file():
        raise RuntimeError('MONTH_CLOSE_DATABASE_NOT_FOUND')
    uri = Path(path).resolve().as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    con = sqlite3.connect(uri, uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout=10000')
    if readonly:
        con.execute('PRAGMA query_only=ON')
    else:
        con.execute('PRAGMA foreign_keys=ON')
    return con


def read_purchases(con, cutoff):
    purchases = defaultdict(int)
    for r in con.execute('SELECT date,net,purchase_method FROM wheat_receipts'):
        if str(r['purchase_method'] or '').strip() == 'Boshlang‘ich zaxira':
            continue
        d = business_date(r['date'])
        if d > cutoff:
            continue
        q = grams(r['net'])
        purchases[d] += q
    return purchases


def read_entries(con, cutoff):
    # Migration is installed explicitly by the guarded deployment, NEVER on GET.
    rows = con.execute('''SELECT u.id,u.use_date,u.grams,u.document_ref,u.note,
                      u.actor_user_id,u.created_at FROM dc_month_wheat_usage u
                      WHERE u.use_date<=? ORDER BY u.use_date,u.id''', (cutoff.isoformat(),)).fetchall()
    return [dict(row) for row in rows]


def get_accounting(con, cutoff):
    purchases = read_purchases(con, cutoff)
    uses = read_entries(con, cutoff)
    usage_by_day = defaultdict(int)
    for row in uses:
        use_day = business_date(row['use_date'])
        if not START <= use_day <= END:
            raise RuntimeError('STOP_USAGE_OUTSIDE_MONTH')
        usage_by_day[use_day] += int(row['grams'])
    purchase_total = sum(purchases.values())
    used_total = sum(usage_by_day.values())
    remaining = purchase_total - used_total
    # Validate the complete daily ledger, not just the final sum. No negative
    # remaining balance may be masked by purchases made later.
    rolling = 0
    for d in sorted(set(purchases) | set(usage_by_day)):
        rolling += purchases[d] - usage_by_day[d]
        if rolling < 0:
            raise ValueError('Sarf mavjud bug‘doydan ortiq: '+d.strftime('%d.%m.%Y'))
    return {'purchases_grams':purchase_total, 'used_grams':used_total,
            'remaining_grams':remaining, 'count':len(uses), 'rows':uses}


def read_preview(database_path, cutoff):
    with connect(database_path, readonly=True) as con:
        con.execute('BEGIN')
        accounting = get_accounting(con, cutoff)
    return accounting


def add_new_entry(dbpath, *, use_day, use_grams, document, note, actor, token):
    with connect(dbpath, readonly=False) as con:
        con.execute('BEGIN IMMEDIATE')
        existing = con.execute('''SELECT use_date,grams,document_ref,note,actor_user_id
                                  FROM dc_month_wheat_usage WHERE operation_token=?''', (token,)).fetchone()
        if existing:
            if (existing['use_date'],existing['grams'],existing['document_ref'],existing['note'],existing['actor_user_id']) != (
                    use_day.isoformat(),use_grams,document,note,actor):
                raise ValueError('Ushbu amal tokeni boshqa yozuvga ishlatilgan.')
            return 'ALREADY_SAVED'
        now = datetime.now(ZoneInfo('Asia/Tashkent')).date()
        cutoff = min(now, END)
        if not START <= use_day <= cutoff:
            raise ValueError('Faqat 2026-yil noyabrning bugungacha sanasini kiriting.')
        get_accounting(con, cutoff)
        # New row is visible within same SQL write transaction. This is an
        # additive journal; no historical consumption, production or ROP updates.
        con.execute('''INSERT INTO dc_month_wheat_usage
            (use_date,grams,document_ref,note,actor_user_id,operation_token)
            VALUES(?,?,?,?,?,?)''',
            (use_day.isoformat(),use_grams,document,note,actor,token))
        get_accounting(con, cutoff)  # fail closed if any daily balance becomes negative
        return 'SAVED'


def register_used_wheat(app, login_required, current_user, database_path, resolve_database_path):
    if 'dc_month_used_wheat' in app.view_functions:
        raise RuntimeError('USED_WHEAT_ROUTE_ALREADY_REGISTERED')

    @app.route('/oyni-yopish/bugdoy-sarfi', methods=['GET','POST'], endpoint='dc_month_used_wheat')
    @login_required
    def dc_month_used_wheat():
        user = current_user()
        if not user or user['role'] not in ('buxgalter', 'rahbar'):
            abort(403)
        is_accountant = user['role'] == 'buxgalter'
        now = datetime.now(ZoneInfo('Asia/Tashkent')).date()
        cutoff = min(now, END)
        if now < START:
            abort(400, description='MONTH_NOT_STARTED')
        serializer = URLSafeTimedSerializer(app.secret_key, salt='dc-month-used-wheat-20261128-v1')
        try:
            dbpath = resolve_database_path(database_path)
        except RuntimeError:
            app.logger.exception('USED_WHEAT_DB_PATH_STOP')
            abort(503, description='Oy nazorati bazasi topilmadi.')
        if request.method == 'POST':
            if not is_accountant:
                abort(403)
            try:
                signature = request.form.get('operation_token', '')
                claim = serializer.loads(signature, max_age=3600)
                if claim.get('actor') != user['id'] or claim.get('month') != MONTH:
                    raise ValueError('Forma tokeni boshqa foydalanuvchiga tegishli.')
                use_day = business_date(request.form.get('date'))
                if not START <= use_day <= cutoff:
                    raise ValueError('Faqat 2026-yil noyabrning bugungacha sanasini kiriting.')
                amount = grams(request.form.get('qty_kg'))
                document = request.form.get('document_ref','').strip()
                note = request.form.get('note','').strip()
                if not 3 <= len(document) <= 200 or len(note) > 500:
                    raise ValueError('Asoslovchi hujjat (3–200 belgi) va izohni tekshiring.')
                result = add_new_entry(dbpath, use_day=use_day, use_grams=amount,
                                       document=document, note=note, actor=user['id'], token=signature)
                flash('Bug‘doy sarfi saqlandi.' if result=='SAVED' else 'Ushbu sarf avval saqlangan.', 'success')
                return redirect(url_for('dc_month_used_wheat'))
            except (BadSignature, SignatureExpired):
                flash('Forma muddati tugagan. Sahifani yangidan oching.', 'error')
            except (ValueError, sqlite3.Error, RuntimeError) as exc:
                app.logger.warning('USED_WHEAT_SAVE_STOP: %s', type(exc).__name__)
                flash(str(exc) if isinstance(exc, ValueError) else 'Sarf saqlanmadi. Bazani tekshiring.', 'error')
            return redirect(url_for('dc_month_used_wheat'))
        try:
            data = read_preview(dbpath, cutoff)
        except (sqlite3.Error,ValueError,RuntimeError):
            app.logger.exception('USED_WHEAT_READ_STOP')
            abort(503, description='Bug‘doy sarfi hisobini ko‘rsatib bo‘lmadi.')
        operation_token = (serializer.dumps({'actor':user['id'],'month':MONTH,'nonce':secrets.token_urlsafe(24)})
                           if is_accountant else '')
        lang = 'uz-Cyrl' if session.get('ui_language')=='uz-Cyrl' else 'uz-Latn'
        response = app.make_response(render_template('dc_month_used_wheat.html',
                      data=data, kg=kg, current=cutoff.isoformat(), language=lang,
                      is_accountant=is_accountant, operation_token=operation_token))
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        return response
