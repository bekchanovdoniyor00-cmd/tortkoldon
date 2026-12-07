"""Patoq close candidate. Uses existing live schema; never migrates at request time."""
import hashlib
import base64
import binascii
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo
from finance_calculations import calculate_financial_snapshot
from inventory_sales_helpers import product_stocks, bagged_product_stocks
from dc_invoice_numbering import employee_invoice_label

TZ=ZoneInfo('Asia/Tashkent')

def now(): return datetime.now(TZ).isoformat(timespec='microseconds')
def encode(x): return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',',':'),default=str,allow_nan=False)
def digest(x): return hashlib.sha256(x.encode('utf-8')).hexdigest()

def open_period(con):
    rows=con.execute("SELECT * FROM dc_patoq_periods WHERE status='OPEN'").fetchall()
    if len(rows)!=1: raise ValueError('PATOQ_NO_OPEN')
    return dict(rows[0])

# No user passwords, auth tokens, or binary documents are exported.
FIELDS={
 'sales':('id','date','customer','customer_phone','product','qty_kg','price_per_kg','vat_rate','paid','user_id','payment_method'),
 'invoices':('id','sale_id','issued_date','number'),
 'wheat_receipts':('id','date','supplier','gross','tare','net','price_per_kg','vat_rate','purchase_method','note'),
 'wheat_purchase_payments':('id','wheat_receipt_id','payment_date','amount','payment_method'),
 'worker_receipts':('id','sale_id','worker_id','date','amount','payment_method'),
 'opening_debt_receipts':('id','opening_debt_id','worker_id','date','amount','payment_method','received_by'),
 'payments':('id','date','customer','amount'),
 'expenses':('id','date','amount','category','note','payment_method','actual_person','fund_source'),
 'opening_debts':('id','date','customer','customer_phone','amount','due_date','worker_id','note'),
 'accountant_worker_receipts':('id','receipt_id','worker_id','accountant_id','customer','customer_phone','payment_date','amount','payment_method','note'),
 'worker_transfers':('id','worker_id','amount','status','created_at','decided_at','decided_by','payment_method'),
 'accountant_cash_additions':('id','date','amount','payment_method','source','note'),
 'account_cash_transfers':('id','date','from_channel','to_channel','amount','note'),
 'worker_sale_batches':('id','worker_id','customer','customer_phone','sale_date','total','paid'),
 'worker_sale_batch_payments':('id','batch_id','payment_method','amount','created_at'),
 'production':('id','date','wheat_kg','raw_wheat_kg','flour_kg','bran_kg','muchka_kg','telashka_kg','note'),
 'rop_receipts':('id','period_id','day','qty_kg','from_warehouse','note'),
 'rop_measurements':('id','period_id','day','qty_kg','document_ref','movement_state'),
 'rop_grain_waste':('id','period_id','day','document_ref','qty_kg','note'),
 'daily_finished_stock_receipts':('id','receipt_date','product','qty_kg'),
 'finished_stock_adjustments':('id','adjustment_date','product','qty_delta_kg'),
 'sale_cancellations':('sale_id','cancelled_at'),
}

def bound_rows(con, table, period):
    # Every table listed here has a single numeric PK (cancellations: sale_id).
    key='sale_id' if table=='sale_cancellations' else 'id'
    cols=', '.join('t."'+f+'"' for f in FIELDS[table])
    return [dict(r) for r in con.execute(f'''SELECT {cols} FROM "{table}" t
        JOIN dc_patoq_bindings b ON b.table_name=? AND b.row_key=json_array(t."{key}")
        WHERE b.period_id=? ORDER BY t."{key}"''',(table,period))]

def snapshot(con, period):
    p=open_period(con)
    if p['id']!=period: raise ValueError('PATOQ_CHANGED')
    rows={t:bound_rows(con,t,period) for t in FIELDS}
    for r in rows['invoices']: r['label']=employee_invoice_label(con,r['id'])
    finance=calculate_financial_snapshot(con)
    debts=[{'customer':g['customer'],'phone':g['phone'],'balance':str(g['debt'])} for g in finance['customers'].values() if g['debt']>0]
    debts.sort(key=lambda r:(r['customer'],r['phone']))
    cancelled={r[0] for r in con.execute('SELECT sale_id FROM sale_cancellations')}
    active=[r for r in rows['sales'] if r['id'] not in cancelled]
    for r in rows['sales']: r['cancelled']=r['id'] in cancelled
    def total(items,field): return sum((Decimal(str(r[field] or 0)) for r in items),Decimal(0))
    sale_amounts={o['id']:o['amount'] for g in finance['customers'].values() for o in g['obligations'] if o['kind']=='sale'}
    gross=sum((Decimal(str(sale_amounts[r['id']])) for r in active),Decimal(0))
    # Existing wheat accounting: all non-opening purchases less recorded usage; never label physical stock.
    wheat_all=Decimal(str(con.execute("SELECT COALESCE(SUM(net),0) FROM wheat_receipts WHERE purchase_method<>?",('Boshlang‘ich zaxira',)).fetchone()[0]))
    used=Decimal(con.execute('SELECT COALESCE(SUM(grams),0) FROM dc_month_wheat_usage').fetchone()[0])/1000
    used+=Decimal(con.execute('SELECT COALESCE(SUM(grams),0) FROM dc_patoq_wheat_usage').fetchone()[0])/1000
    received=total(rows['sales'],'paid')+total(rows['worker_receipts'],'amount')+total(rows['opening_debt_receipts'],'amount')+total(rows['payments'],'amount')
    stocks=product_stocks(con); bags=bagged_product_stocks(con)
    carry=con.execute('SELECT grams,source_snapshot_sha FROM dc_patoq_wheat_carry WHERE period_id=?',(period,)).fetchone()
    purchased=total([r for r in rows['wheat_receipts'] if r['purchase_method']!='Boshlang‘ich zaxira'],'net')
    period_used=Decimal(con.execute('SELECT COALESCE(SUM(grams),0) FROM dc_patoq_wheat_usage WHERE period_id=?',(period,)).fetchone()[0])/1000
    # Old initial period has no verified carry. Do not present purchases as actual physical stock.
    opening=Decimal(carry['grams'])/1000 if carry else None
    accounting=opening+purchased-period_used if carry else wheat_all-used
    wheat={'opening_verified_kg':str(opening) if opening is not None else None,
           'recorded_usage_kg':str(period_used if carry else used),
           'accounting_kg':str(accounting), 'source_snapshot_sha':carry['source_snapshot_sha'] if carry else None}
    stocks_total=sum((Decimal(str(q)) for q in stocks.values()),Decimal(0))
    summary={'invoice_count':len(rows['invoices']),'sales_kg':str(total(active,'qty_kg')),'sales_sum':str(gross),'received':str(received),'debt':str(finance['totals']['debt']), 'wheat_purchased':str(total([r for r in rows['wheat_receipts'] if r['purchase_method']!='Boshlang‘ich zaxira'],'net')),'wheat_remaining_accounting':str(accounting),'finished_stock_kg':str(stocks_total)}
    return {'period':p,'summary':summary,'stocks':stocks,'bags':bags,'wheat':wheat,'debts':debts,'rows':rows,'mutation_max':con.execute('SELECT COALESCE(MAX(id),0) FROM dc_patoq_mutations').fetchone()[0]}

def backup_locked(con, folder):
    source=con.execute('PRAGMA database_list').fetchone()[2]
    if not source: raise ValueError('PATOQ_BACKUP_FILE_REQUIRED')
    folder=Path(folder); folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,name=tempfile.mkstemp(prefix='patoq_before_close_',suffix='.db',dir=folder); os.close(fd)
    try:
        src=sqlite3.connect(Path(source).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
        dst=sqlite3.connect(name)
        try:
            src.backup(dst)
            if dst.execute('PRAGMA quick_check').fetchone()[0]!='ok': raise ValueError('PATOQ_BACKUP_CHECK_FAILED')
        finally: dst.close(); src.close()
        return hashlib.sha256(Path(name).read_bytes()).hexdigest()
    except BaseException:
        Path(name).unlink(missing_ok=True); raise

def measured_grams(raw):
    try:
        if not isinstance(raw,str) or len(raw)>25 or not raw.strip(): raise ValueError('PATOQ_WHEAT_REQUIRED')
        n=Decimal(raw.strip().replace(',','.'))*1000
        if not n.is_finite() or n<0 or n>10**12 or n!=n.to_integral_value(): raise ValueError('PATOQ_WHEAT_INVALID')
        return int(n)
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError('PATOQ_WHEAT_INVALID') from exc

def close_period(con, period, expected, actor, token, backup_folder, physical_kg=None):
    if con.in_transaction: raise ValueError('PATOQ_TRANSACTION_ALREADY_STARTED')
    con.execute('BEGIN IMMEDIATE')
    try:
        prev=con.execute('SELECT closed_id,opened_id,actor_id FROM dc_patoq_closes WHERE token=?',(token,)).fetchone()
        if prev:
            if prev['actor_id']!=actor or prev['closed_id']!=period: raise ValueError('PATOQ_TOKEN_CONFLICT')
            con.rollback(); return prev['opened_id']
        p=open_period(con)
        if p['id']!=period: raise ValueError('PATOQ_CHANGED')
        if con.execute('PRAGMA quick_check').fetchone()[0]!='ok': raise ValueError('PATOQ_INTEGRITY_FAILED')
        data=snapshot(con,period); payload=encode(data); sha=digest(payload)
        if sha!=expected: raise ValueError('PATOQ_DATA_CHANGED')
        if Decimal(data['summary']['wheat_remaining_accounting'])<0: raise ValueError('PATOQ_NEGATIVE_WHEAT')
        physical=measured_grams(physical_kg)
        # Freeze original-format report in the same closing transaction; never regenerate
        # closed debt balances from the changing current database.
        from unified_excel_export import build_patoq_unified_excel
        backup_sha=backup_locked(con,backup_folder)
        stamp=now(); new=period+1
        report=build_patoq_unified_excel(con,dict(p,report_closed_at=stamp))
        data['unified_excel']={'base64':base64.b64encode(report).decode('ascii'),'sha256':hashlib.sha256(report).hexdigest()}
        # Physical stock is explicitly attested by the closing accountant, not inferred from purchases.
        data['closure']={'closed_at':stamp,'next_started_at':stamp,'verified_wheat_kg':str(Decimal(physical)/1000),'actor_id':actor}
        payload=encode(data); sha=digest(payload)
        con.execute('INSERT INTO dc_patoq_snapshots VALUES(?,?,?,?,?,?,?)',(sha,period,payload,sha,actor,'user_confirmed_close',stamp))
        con.execute("UPDATE dc_patoq_periods SET status='CLOSED',closed_at=?,snapshot_sha=? WHERE id=? AND status='OPEN'",(stamp,sha,period))
        con.execute("INSERT INTO dc_patoq_periods(id,started_at,status) VALUES(?,?,'OPEN')",(new,stamp))
        con.execute('INSERT INTO dc_patoq_wheat_carry(period_id,grams,source_snapshot_sha) VALUES(?,?,?)',(new,physical,sha))
        con.execute('INSERT INTO dc_patoq_closes VALUES(?,?,?,?,?,?,?,?)',(token,sha,period,new,actor,backup_sha,sha,stamp))
        con.execute('INSERT INTO dc_patoq_audit(action,actor_id,payload,created_at) VALUES(?,?,?,?)',('PATOQ_CLOSE',actor,encode({'closed':period,'opened':new,'snapshot_sha':sha,'backup_sha':backup_sha}),stamp))
        con.commit(); return new
    except BaseException:
        con.rollback(); raise

def read_report(con, period):
    p=con.execute('SELECT * FROM dc_patoq_periods WHERE id=?',(period,)).fetchone()
    if not p: raise ValueError('PATOQ_NOT_FOUND')
    if p['status']=='OPEN': return snapshot(con,period)
    r=con.execute('SELECT payload,payload_sha FROM dc_patoq_snapshots WHERE id=? AND period_id=?',(p['snapshot_sha'],period)).fetchone()
    if not r or digest(r['payload'])!=r['payload_sha'] or r['payload_sha']!=p['snapshot_sha']: raise ValueError('PATOQ_ARCHIVE_INVALID')
    return json.loads(r['payload'])

def unified_period_workbook(con,period):
    p=con.execute('SELECT * FROM dc_patoq_periods WHERE id=?',(period,)).fetchone()
    if not p: raise ValueError('PATOQ_NOT_FOUND')
    if p['status']=='OPEN':
        from unified_excel_export import build_patoq_unified_excel
        return BytesIO(build_patoq_unified_excel(con,dict(p)))
    data=read_report(con,period)
    frozen=data.get('unified_excel')
    if not isinstance(frozen,dict): raise ValueError('PATOQ_LEGACY_ARCHIVE_MISSING')
    try: raw=base64.b64decode(frozen['base64'],validate=True)
    except (KeyError,TypeError,binascii.Error) as exc: raise ValueError('PATOQ_EXCEL_INVALID') from exc
    if hashlib.sha256(raw).hexdigest()!=frozen.get('sha256'): raise ValueError('PATOQ_EXCEL_INVALID')
    return BytesIO(raw)

def visible_stocks(stocks):
    retired={'1-nav un','1-navli un','Un (eski yozuv)','Un eski yozuv'}
    return {k:v for k,v in stocks.items() if k not in retired or Decimal(str(v))!=0}

REPORT_SHEETS={
 'all':None,'finance':None,
 'wheat':{'wheat_receipts','wheat_purchase_payments'},
 'cleaning':{'production','rop_receipts','rop_measurements','rop_grain_waste'},
 'production':{'production','rop_receipts','rop_measurements','rop_grain_waste','daily_finished_stock_receipts'},
 'sales':{'sales','invoices','worker_sale_batches','worker_sale_batch_payments','sale_cancellations'},
 'debtors':{'Qarzlar','opening_debts'},
 'payments':{'sales','worker_receipts','opening_debt_receipts','payments','accountant_worker_receipts','worker_sale_batch_payments'},
 'expenses':{'expenses'},'stocks':{'Ombor','daily_finished_stock_receipts','finished_stock_adjustments'},
 'cash':{'worker_transfers','accountant_worker_receipts','opening_debt_receipts','accountant_cash_additions','account_cash_transfers'},
}

def workbook(data, kind='all'):
    if kind not in REPORT_SHEETS: raise ValueError('PATOQ_REPORT_KIND')
    selected=REPORT_SHEETS[kind]
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb=Workbook(); ws=wb.active; ws.title='Patoq'
    def safe(v):
        if isinstance(v,str) and v.startswith(('=','+','-','@')): return "'"+v
        return v
    ws.append(['Patoq',data['period']['id']]); ws.append(['Boshlanish',data['period']['started_at']]);
    ws.append(['Hisobot turi',kind]); ws.append(['Qarz va ombor qoldiqlari — patoq yakunidagi umumiy holat; to‘lovlar va sotuvlar — patoq yozuvlari'])
    if data.get('closure'):
        ws.append(['Yopilish',data['closure']['closed_at']]); ws.append(['Haqiqiy bug‘doy qoldig‘i (kg)',float(data['closure']['verified_wheat_kg'])]); ws.append(['Keyingi patoq boshlanishi',data['closure']['next_started_at']])
    if data.get('wheat',{}).get('opening_verified_kg') is not None:
        ws.append(['Tasdiqlangan boshlang‘ich bug‘doy (kg)',float(data['wheat']['opening_verified_kg'])])
    for k,v in data['summary'].items(): ws.append([k,float(v)])
    def sheet(name,rows):
        if selected is not None and name not in selected: return
        sh=wb.create_sheet(name[:31]);
        if not rows: return
        cols=list(rows[0]); sh.append(cols)
        for r in rows: sh.append([safe(r.get(k)) for k in cols])
        sh.freeze_panes='A2'; sh.auto_filter.ref=sh.dimensions
        for c in sh[1]: c.font=Font(bold=True,color='FFFFFF'); c.fill=PatternFill('solid',fgColor='17365D')
    sheet('Ombor',[{'product':k,'kg':v,'bags25':data['bags'].get(k,{}).get('25',data['bags'].get(k,{}).get(25)), 'bags50':data['bags'].get(k,{}).get('50',data['bags'].get(k,{}).get(50))} for k,v in visible_stocks(data['stocks']).items()]); sheet('Qarzlar',data['debts'])
    for t,rows in data['rows'].items(): sheet(t,rows)
    stream=BytesIO(); wb.save(stream); stream.seek(0); return stream

def register(app,login_required,current_user,db):
    from flask import abort, flash, redirect, render_template, request, send_file, url_for
    from itsdangerous import URLSafeTimedSerializer, BadSignature
    signer=URLSafeTimedSerializer(app.secret_key,salt='dc-patoq-close-v1')
    @app.route('/oyni-yopish',methods=['GET','POST'],endpoint='month_close_preview')
    @login_required
    def page():
        user=current_user()
        if not user or user['role'] not in ('buxgalter','rahbar'): abort(403)
        try:
            if request.method=='POST':
                if user['role']!='buxgalter': abort(403)
                if os.environ.get('DC_PATOQ_CLOSE_ENABLED')!='1': abort(503,description='Patoq close not enabled')
                if request.form.get('confirm')!='yes': abort(400)
                token=request.form.get('operation_token',''); claim=signer.loads(token,max_age=900)
                if claim['actor']!=user['id']: abort(403)
                if claim.get('day')!=datetime.now(TZ).date().isoformat(): raise ValueError('PATOQ_DATE_CHANGED')
                with db() as con:
                    new=close_period(con,claim['period'],claim['sha'],user['id'],token,os.environ.get('ERP_BACKUP_DIR') or os.environ.get('BACKUP_DIR') or str(Path(app.root_path).parent/'patoq_backups'),request.form.get('physical_kg'))
                return redirect(url_for('month_close_preview',closed=new-1))
            step=request.args.get('step','1')
            if step not in ('1','2','3'): abort(400)
            with db() as con:
                con.execute('BEGIN'); p=open_period(con); data=snapshot(con,p['id'])
                archives=[dict(r) for r in con.execute("SELECT id,started_at,closed_at FROM dc_patoq_periods WHERE status='CLOSED' ORDER BY id DESC")]
            token=signer.dumps({'actor':user['id'],'period':p['id'],'sha':digest(encode(data)),'day':datetime.now(TZ).date().isoformat()})
            closed=request.args.get('closed',type=int)
            return render_template('dc_patoq_close.html',step=int(step),data=data,period=p,archives=archives,visible_stocks=visible_stocks(data['stocks']),close_date=datetime.now(TZ).strftime('%d.%m.%Y'),closed=closed if any(a['id']==closed for a in archives) else None,token=token,can_close=user['role']=='buxgalter' and os.environ.get('DC_PATOQ_CLOSE_ENABLED')=='1')
        except (ValueError,sqlite3.Error,BadSignature,OSError) as exc:
            app.logger.warning('PATOQ_STOP: %s',type(exc).__name__)
            if request.method=='POST':
                flash('Patoq yopilmadi. Ma’lumotlarni yangidan tekshiring.','error'); return redirect(url_for('month_close_preview'))
            abort(503,description='Patoq ma’lumotlarini tekshirib bo‘lmadi.')
    @app.get('/oyni-yopish/<int:period>/excel',endpoint='dc_patoq_excel')
    @login_required
    def excel(period):
        if current_user()['role'] not in ('buxgalter','rahbar'): abort(403)
        from contextlib import closing
        kind=request.args.get('kind','all')
        if kind not in REPORT_SHEETS: abort(400)
        try:
            with closing(db()) as con:
                con.execute('BEGIN')
                stream=unified_period_workbook(con,period) if kind=='all' else workbook(read_report(con,period),kind)
            name=f'tortkuldon_yagona_hisobot_patoq_{period}.xlsx' if kind=='all' else f'patoq_{period}_{kind}.xlsx'
            return send_file(stream,as_attachment=True,download_name=name,mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',max_age=0)
        except (ValueError,sqlite3.Error,OSError): abort(400,description='Patoq hisobotini olish imkoni bo‘lmadi.')

def period_export(db, current_user, kind, *, default=False):
    """Explicit patoq mode for existing Excel routes. Date-filter mode stays unchanged."""
    from flask import request, abort, send_file
    raw=request.args.get('patoq')
    if raw is None:
        if not default or request.args.get('start') or request.args.get('end') or request.args.get('mode')=='legacy': return None
        raw='current'
    if request.args.get('start') or request.args.get('end'): abort(400,description='Patoq yoki sana oralig‘idan birini tanlang.')
    if kind not in REPORT_SHEETS: abort(400)
    if current_user()['role'] not in ('buxgalter','rahbar'): abort(403)
    from contextlib import closing
    try:
        with closing(db()) as con:
            con.execute('BEGIN')
            period=open_period(con)['id'] if raw=='current' else int(raw)
            stream=unified_period_workbook(con,period) if kind=='all' else workbook(read_report(con,period),kind)
        name=f'tortkuldon_yagona_hisobot_patoq_{period}.xlsx' if kind=='all' else f'patoq_{period}_{kind}.xlsx'
        return send_file(stream,as_attachment=True,download_name=name,mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',max_age=0)
    except (ValueError,sqlite3.Error): abort(400,description='Patoq hisobotini olish imkoni bo‘lmadi.')
