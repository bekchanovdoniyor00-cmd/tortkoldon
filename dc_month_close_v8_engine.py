#!/usr/bin/env python3
"""DonControl ERP month-close live preview: V8-proven inventory reconciliation, READ ONLY.

Open only SQLite mode=ro/query_only. Do not copy ROP movements into warehouse,
do not move old inventory, create sales, or close an active patoq/month.
"""
import base64
import datetime as dt
import json
import sqlite3
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

DB = Path('/home/ubuntu/tortkoldon/tortkuldon.db')
MONTH = '2026-11'
MONTH_START = dt.date(2026, 11, 1)
LEGACY_END = dt.date(2026, 11, 16)
MONTH_END = dt.date(2026, 11, 30)
PRODUCTS = ('Sara', 'Yevro', 'Zar Bug‘doy', 'Robiya', '1-nav un',
            'Qora un', 'Kepak', 'Muchka', 'Telashka atxod')
BAGGED_PRODUCTS = frozenset(PRODUCTS[:5])
FLOUR_PRODUCTS = frozenset(PRODUCTS[:6])
BYPRODUCT_COLUMNS = {'Kepak': 'bran_kg', 'Muchka': 'muchka_kg',
                     'Telashka atxod': 'telashka_kg'}
REQUIRED = ('sales', 'sale_cancellations', 'production',
            'production_flour_types', 'flour_packaging', 'flour_packaging_lines',
            'daily_finished_stock_receipts', 'opening_product_stocks',
            'opening_bagged_product_stocks', 'finished_stock_adjustments',
            'bagged_production_lines', 'bagged_sale_deductions')
D = Decimal
ZERO = D('0')


def qty(x):
    if x is None:
        return ZERO
    v = D(str(x))
    if not v.is_finite():
        raise ValueError('NON_FINITE_QUANTITY')
    return v


def f(x):
    return str(qty(x).quantize(D('0.001')))


def day(x):
    if x is None:
        return None
    t = str(x).strip()
    for candidate in (t, t[:10]):
        for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d.%m.%Y', '%Y/%m/%d',
                    '%Y-%m-%d %H:%M:%S'):
            try:
                return dt.datetime.strptime(candidate, fmt).date()
            except ValueError:
                pass
    return None


def date_ok(r, col, cutoff):
    d = day(r.get(col))
    return d is not None and d <= cutoff


def table_exists(con, name):
    return con.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?',
                       ('table', name)).fetchone() is not None


def allrows(con, name):
    return [dict(r) for r in con.execute('SELECT * FROM "' + name + '"')]


def sumkg(rr, field='qty_kg'):
    return sum((qty(x.get(field)) for x in rr), ZERO)


def rows_by_date(rr, parent, col, cutoff):
    return [x for x in rr if x.get(parent) is not None and date_ok(x[parent], col, cutoff)]


def tier(d):
    if d is None:
        return 'UNKNOWN'
    if d < MONTH_START:
        return 'OLD'
    if d <= LEGACY_END:
        return '07_16'
    if d <= MONTH_END:
        return '17_30'
    return 'POST_MONTH'


def summarize(con, *, cutoff, local=False):
    # No request-time stdout prints.
    if con.execute('PRAGMA query_only').fetchone()[0] != 1:
        raise RuntimeError('NOT_QUERY_ONLY')
    missing = [x for x in REQUIRED if not table_exists(con,x)]
    if missing:
        raise RuntimeError('SCHEMA_TABLE_MISSING=' + ','.join(missing))
    # Query only; explicit preflight also checks integrity.
    quick = con.execute('PRAGMA quick_check').fetchone()[0]
    if quick != 'ok':
        raise RuntimeError('DB_QUICK_CHECK_STOP=' + str(quick))
    # Read the ledgers for one consistent report.
    tbl = {t:allrows(con,t) for t in REQUIRED}
    production = {r['id']:r for r in tbl['production']}
    packaging = {r['id']:r for r in tbl['flour_packaging']}
    cancels = {r['sale_id']:r for r in tbl['sale_cancellations']}
    all_sales = [r for r in tbl['sales'] if date_ok(r,'date',cutoff)]
    active = []
    unknown_cancellations = []
    for sale in all_sales:
        cancel = cancels.get(sale['id'])
        if cancel:
            cd = day(cancel.get('cancelled_at'))
            if cd is None:
                unknown_cancellations.append(sale['id'])
                continue
            if cd <= cutoff:
                continue
        active.append(sale)
    if unknown_cancellations:
        raise RuntimeError('UNCLASSIFIED_CANCELLED_SALES_IDS=' + ','.join(map(str,unknown_cancellations)))
    prod_by_product = defaultdict(list)
    pack_by_product = defaultdict(list)
    if tbl['production_flour_types']:
        for x in tbl['production_flour_types']:
            p = production.get(x['production_id'])
            if p and date_ok(p,'date',cutoff):
                prod_by_product[x['product']].append((day(p['date']),qty(x['qty_kg'])))
    for x in tbl['production']:
        if not date_ok(x,'date',cutoff):
            continue
        for product,column in BYPRODUCT_COLUMNS.items():
            value=qty(x.get(column))
            if value:
                prod_by_product[product].append((day(x['date']),value))
    for x in tbl['flour_packaging_lines']:
        p=packaging.get(x['packaging_id'])
        if p and date_ok(p,'date',cutoff):
            amount=qty(x.get('bag_kg'))*qty(x.get('bag_count'))
            pack_by_product[x['product']].append((day(p['date']),amount))
    early_daily=[r for r in tbl['daily_finished_stock_receipts']
                 if date_ok(r,'receipt_date',cutoff) and tier(day(r['receipt_date']))=='07_16']
    all_daily=[r for r in tbl['daily_finished_stock_receipts'] if date_ok(r,'receipt_date',cutoff)]
    all_adjustments=[r for r in tbl['finished_stock_adjustments'] if date_ok(r,'adjustment_date',cutoff)]
    # Preserve ledger and per-bag reconciliation.

    # ERP current stock is a separate independent helper for comparison; no writes.
    # For a historical month after new transactions, LIVE comparison is informational only.
    live_kg={}
    live_bags={}
    if not local:
        from business_dates import _business_date_key
        from inventory_sales_helpers import product_stocks, bagged_product_stocks
        con.create_function('business_date_key',1,_business_date_key)
        live_kg=product_stocks(con)
        live_bags=bagged_product_stocks(con)

    # Marker to distinguish a historic cutoff from today's LIVE stock.
    newer=False
    dated_tbls={
        'sales':'date','production':'date','flour_packaging':'date',
        'daily_finished_stock_receipts':'receipt_date',
        'finished_stock_adjustments':'adjustment_date',
        'opening_product_stocks':'stock_date',
        'opening_bagged_product_stocks':'stock_date',
        'sale_cancellations':'cancelled_at',
    }
    for name,col in dated_tbls.items():
        if any((day(r.get(col)) or dt.date.min)>cutoff for r in tbl[name]):
            newer=True
            break

    report={
        'audit':'DONCONTROL_V8_ALL_PRODUCTS_READ_ONLY',
        'target_month':MONTH, 'as_of':cutoff.isoformat(), 'db_quick_check':quick,
        'source':'ACTIVE_SQLITE_MODE_RO',
        'products':[], 'findings':[],
        'counts':{'production_rows':len(tbl['production']),
                  'packaging_lines':len(tbl['flour_packaging_lines']),
                  'daily_receipts':len(all_daily),
                  'sale_rows_asof':len(all_sales),
                  'active_sales_asof':len(active),
                  'adjustments_asof':len(all_adjustments)},
        'policy':{'old_opening_sales_not_recorded_in_erp':'USER_CONFIRMED',
                  'no_new_synthetic_sales':True,
                  'no_delete_opening_adjustment':True,
                  'bunker_flour_excluded':True,
                  'ready_bagging_included':True,
                  'rop_transfer_excluded':True,
                  'cleaned_wheat_excluded':True,
                  'read_only':True, 'no_month_close':True,
                  'no_deploy':True, 'no_github_push':True},
        'temporal_cutoff_has_newer_records':newer,
        'month_close_permitted':False,
    }
    for product in PRODUCTS:
        op_loose=[r for r in tbl['opening_product_stocks'] if r['product']==product and date_ok(r,'stock_date',cutoff)]
        op_bags=[r for r in tbl['opening_bagged_product_stocks'] if r['product']==product and date_ok(r,'stock_date',cutoff)]
        if len(op_loose)>1 or len(op_bags)>1:
            raise RuntimeError('DUPLICATE_OPENING_PRODUCT='+product)
        op_kg = sumkg(op_loose)
        op_bag_kg = sum((qty(r.get('bag_25_count'))*25+qty(r.get('bag_50_count'))*50 for r in op_bags),ZERO)
        opens=op_kg+op_bag_kg
        opening_dates=[day(r['stock_date']) for r in op_loose+op_bags]
        # Same precedence as product_stocks(): kg-opening primary if both exist.
        priority_date=(day(op_loose[0]['stock_date']) if op_loose else
                       day(op_bags[0]['stock_date']) if op_bags else None)
        productions=prod_by_product[product]
        packaged=pack_by_product[product]
        if priority_date:
            product_made=[(d,v) for d,v in productions if d>=priority_date]
            bag_made=[(d,v) for d,v in packaged if d>=priority_date]
        else:
            product_made=productions
            bag_made=packaged
        product_sales=[s for s in active if s['product']==product and
                       (priority_date is None or day(s['date'])>=priority_date)]
        daily=[r for r in all_daily if r['product']==product]
        adjustments=[r for r in all_adjustments if r['product']==product]
        made_production=sum((x[1] for x in product_made),ZERO)
        made_packed=sum((x[1] for x in bag_made),ZERO)
        daily_total=sumkg(daily)
        adjustment_total=sumkg(adjustments,'qty_delta_kg')
        sales_total=sumkg(product_sales)
        calculated=opens+made_production+made_packed+daily_total+adjustment_total-sales_total
        # Retain complete source split for diagnostic, not as a lossy filter.
        production_early=sum((q for d,q in productions if tier(d)=='07_16'), ZERO)
        production_late=sum((q for d,q in productions if tier(d)=='17_30'), ZERO)
        packed_early=sum((q for d,q in packaged if tier(d)=='07_16'), ZERO)
        packed_late=sum((q for d,q in packaged if tier(d)=='17_30'), ZERO)
        daily_early=sum((qty(x['qty_kg']) for x in daily if tier(day(x['receipt_date']))=='07_16'),ZERO)
        daily_late=sum((qty(x['qty_kg']) for x in daily if tier(day(x['receipt_date']))=='17_30'),ZERO)
        kg_actual=qty(live_kg[product]) if product in live_kg else None
        kg_difference=(calculated-kg_actual) if kg_actual is not None and not newer else None
        # Bag count independently reconstructed from bagged ledger (not loose/bunker).
        bag_result=None
        if product in BAGGED_PRODUCTS:
            bag_open=op_bags[0] if op_bags else None
            bag_open_date=day(bag_open['stock_date']) if bag_open else None
            b={25:qty(bag_open['bag_25_count']) if bag_open else ZERO,
               50:qty(bag_open['bag_50_count']) if bag_open else ZERO}
            def can_count(date):
                return date is not None and (bag_open_date is None or date>=bag_open_date)
            for r in tbl['bagged_production_lines']:
                p=production.get(r['production_id'])
                if r['product']==product and p and date_ok(p,'date',cutoff):
                    d=day(p['date']); size=int(r['bag_kg'])
                    if size in b and can_count(d): b[size]+=qty(r['bag_count'])
            for r in tbl['flour_packaging_lines']:
                p=packaging.get(r['packaging_id'])
                if r['product']==product and p and date_ok(p,'date',cutoff):
                    d=day(p['date']); size=int(r['bag_kg'])
                    if size in b and can_count(d): b[size]+=qty(r['bag_count'])
            for r in daily:
                if can_count(day(r['receipt_date'])):
                    b[25]+=qty(r.get('bag_25_count'));b[50]+=qty(r.get('bag_50_count'))
            for r in adjustments:
                if can_count(day(r['adjustment_date'])):
                    b[25]+=qty(r.get('bag_25_delta'));b[50]+=qty(r.get('bag_50_delta'))
            deduct={r['sale_id']:r for r in tbl['bagged_sale_deductions'] if r['product']==product}
            for s in active:
                if s['product']!=product or not can_count(day(s['date'])): continue
                deduction=deduct.get(s['id'])
                if deduction:
                    size=int(deduction['bag_kg']); count=qty(deduction['bag_count'])
                elif s.get('sale_mode')=='qop':
                    try:
                        size=int(s.get('bag_kg') or 0)
                        count=qty(s.get('bag_count'))
                        if qty(s.get('bag_kg'))!=size or qty(s.get('qty_kg'))!=size*count or count<=0 or count!=count.to_integral_value():
                            continue
                    except (ValueError,TypeError):
                        continue
                else:
                    continue
                if size in b: b[size]-=count
            bag_result={'bag_25':f(b[25]),'bag_50':f(b[50]),
                        'kg_from_bags':f(b[25]*25+b[50]*50),
                        'kg_vs_product_difference':f(calculated-(b[25]*25+b[50]*50)),
                        'erp_current_bags':(live_bags.get(product) if not newer else None)}
        # User confirmed original openings were for goods sold BEFORE ERP sale entry;
        # do not create a second real sale or call these three adjustments errors.
        reversal=[]
        for o in op_loose+op_bags:
            opening_amt=(qty(o.get('qty_kg')) if 'qty_kg' in o else
                         qty(o.get('bag_25_count'))*25+qty(o.get('bag_50_count'))*50)
            match=[x for x in adjustments if qty(x['qty_delta_kg']) == -opening_amt and day(x['adjustment_date'])>=day(o['stock_date'])]
            if len(match)==1 and product in ('Sara','Zar Bug‘doy','Muchka'):
                reversal.append({'opening_kg':f(opening_amt),
                                 'adjustment_id':match[0]['id'],
                                 'reversed_kg':f(-opening_amt),
                                 'net_kg':'0.000',
                                 'reason':'USER_CONFIRMED_OLD_SALES_NOT_IN_ERP'})
        detail={
            'product':product,'opening_kg':f(opens),
            'production_output_07_16_kg':f(production_early),
            'finished_packaging_07_16_kg':f(packed_early),
            'daily_receipts_07_16_kg':f(daily_early),
            'production_output_17plus_kg':f(production_late),
            'finished_packaging_17plus_kg':f(packed_late),
            'daily_receipts_17plus_kg':f(daily_late),
            'all_production_effective_kg':f(made_production),
            'all_packaging_effective_kg':f(made_packed),
            'all_daily_effective_kg':f(daily_total),
            'adjustment_net_kg':f(adjustment_total),
            'active_sales_net_kg':f(sales_total),
            'calculated_kg':f(calculated),
            'erp_live_kg':(f(kg_actual) if kg_actual is not None and not newer else None),
            'difference_kg':(f(kg_difference) if kg_difference is not None else None),
            'opening_reversed_unrecorded_old_sales':reversal,
            'bag_stock':bag_result,
        }
        report['products'].append(detail)
        if kg_difference is not None and abs(kg_difference)>D('0.005'):
            report['findings'].append({'kind':'LEDGER_VS_ERP_DIFFERENCE','product':product,'kg':f(kg_difference)})
        if calculated < 0:
            report['findings'].append({'kind':'NEGATIVE_CALCULATED_STOCK','product':product,'kg':f(calculated)})
        if bag_result and abs(qty(bag_result['kg_vs_product_difference']))>D('0.005'):
            report['findings'].append({'kind':'BAG_VS_KG_DIFFERENCE','product':product,'kg':bag_result['kg_vs_product_difference']})
        if product in ('Sara','Zar Bug‘doy','Muchka') and opens>0 and not reversal:
            report['findings'].append({'kind':'OLD_OPENING_REVERSAL_NOT_EXACT','product':product})
        if production_late or packed_late:
            report['findings'].append({'kind':'LEGACY_PRODUCTION_AFTER_16_REVIEW','product':product,
                                       'production_kg':f(production_late),'packed_kg':f(packed_late)})

    if early_daily:
        report['findings'].append({'kind':'EARLY_DAILY_INCLUDED_NOT_DROPPED',
                                   'rows':[{'id':r['id'],'date':r['receipt_date'],'product':r['product'],
                                            'qty_kg':f(r.get('qty_kg'))} for r in early_daily]})
    purchase_rows=[r for r in allrows(con,'wheat_receipts') if date_ok(r,'date',cutoff)] if table_exists(con,'wheat_receipts') else []
    # Opening-wheat records are not real purchases.
    purchase_rows=[r for r in purchase_rows if str(r.get('purchase_method',''))!='Boshlang‘ich zaxira']
    report['wheat_purchase_asof_kg']=f(sumkg(purchase_rows,'net'))
    report['wheat_purchase_asof_count']=len(purchase_rows)
    # New purchases after the original V8 audit are valid; never treat them as errors.
    sara=[r for r in all_daily if r['product']=='Sara' and day(r['receipt_date'])==dt.date(2026,11,24)]
    report['sara_24nov']={'kg':f(sumkg(sara)),
                          'bags_25':int(sum(qty(x.get('bag_25_count')) for x in sara)),
                          'bags_50':int(sum(qty(x.get('bag_50_count')) for x in sara)),
                          'exact_once':len(sara)==1 and sumkg(sara)==D('36350') and
                                       sum(qty(x.get('bag_25_count')) for x in sara)==454 and
                                       sum(qty(x.get('bag_50_count')) for x in sara)==500}
    if not report['sara_24nov']['exact_once']:
        report['findings'].append({'kind':'SARA_24NOV_MISSING_OR_DUPLICATED'})
    report['finished_packaging_kg_excluding_bunker']=f(sum((q for details in pack_by_product.values() for _,q in details),ZERO))
    report['all_nine_stock_matched']=not newer and bool(live_kg) and all(
        x['difference_kg'] is not None and abs(qty(x['difference_kg']))<=D('0.005')
        for x in report['products'])
    report['asof_vs_live_comparable']=not newer and bool(live_kg)
    report['preclose_status']='PREPARE_ONLY_CLOSE_BLOCKED'
    return report


