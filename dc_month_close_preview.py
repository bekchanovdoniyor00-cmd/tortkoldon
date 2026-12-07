"""DonControl ERP: V9 month-close preview, GET only / database STRICT READ ONLY.

The view never closes a month, mutates a ledger or infers a physical wheat balance.
Keep the existing application/business routes intact.
"""
from datetime import date, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path
import re
import sqlite3

from flask import abort, render_template, request, session, make_response

from dc_month_close_v8_engine import summarize, qty, day, table_exists

LABELS = {
    'uz-Latn': {
        'title':'Oyni yopish', 'subtitle':'Noyabr 2026 · tayyorgarlik va nazorat',
        'readonly':'TEST · Faqat ko‘rish', 'blocked':'Haqiqiy yopish bloklangan',
        'summary':'Umumiy hisob', 'stocks':'Mahsulot qoldiqlari', 'sources':'Harakatlar', 'close':'Yopishga tayyorgarlik',
        'total_wheat':'Jami xarid qilingan bug‘doy', 'purchases':'Xaridlar soni',
        'products':'Tekshirilgan mahsulotlar', 'total_stock':'Tayyor mahsulotlar qoldig‘i',
        'wheat_note':'Bu jami xarid. Hozircha ishlatilgan bug‘doy va fizik qoldiq kiritilmagan. ROPga o‘tkazilgan bug‘doy chegirilmaydi.',
        'stock_note':'Hisobiy qoldiq ERP bilan solishtirildi. Bu fizik sanoq tasdiqlanganini bildirmaydi.',
        'history_note':'07–16-noyabrda qoplangan tayyor un hisobda qoladi; 16-noyabrdagi Sara kunlik kirimi ham saqlanadi. Bunker uni hisoblanmaydi.',
        'product':'Mahsulot', 'calculated':'Hisobiy qoldiq, kg', 'erp':'ERP qoldiq, kg',
        'diff':'Farq, kg', 'bags25':'25 kg qop', 'bags50':'50 kg qop',
        'opening':'Boshlang‘ich qoldiq', 'production':'Ishlab chiqarish', 'packed':'Qoplangan tayyor un',
        'daily':'Kunlik kirim', 'adjust':'Tuzatish (+/−)', 'sales':'Faol sotuvlar',
        'stock_pass':'ERP hisobi bilan mos', 'stock_check':'Hisob farqini tekshirish kerak',
        'not_comparable':'Tarixiy kesim — joriy ERP bilan bevosita taqqoslanmaydi',
        'step1':'Patoq to‘xtagani va so‘nggi yozuv tasdiqlansin',
        'step2':'Bug‘doyning haqiqiy fizik qoldig‘i sanalsin',
        'step3':'Ishlatilgan bug‘doy alohida tasdiqlansin',
        'step4':'9 ta mahsulot fizik qoldig‘i qoplar kesimida sanalsin',
        'step5':'Qarzlar, kassa, bank, to‘lov va bekor qilishlar tekshirilsin',
        'step6':'Oy tugasin, backup va yakuniy audit tasdiqlansin',
        'not_yet':'Hali tasdiqlanmagan', 'disabled':'Oyni haqiqiy yopish (hozir bloklangan)',
        'old_adjustment':'Eski sotilgan mahsulotga tegishli 63 250 kg boshlang‘ich qoldiq va teskari tuzatishlar saqlanadi; ularni qayta sotuvga aylantirmaymiz.',
        'sara':'Sara 24.11: 500×50 kg + 454×25 kg = 36 350 kg (bir marta)',
        'sara_issue':'Sara 24.11 kirimini alohida tekshirish kerak',
        'findings':'Tekshirishga chiqarilgan bandlar', 'nothing':'Qo‘shimcha farq aniqlanmadi',
        'v8':'V8 asosidagi o‘qish auditi', 'no_finance':'Qarz va kassa qoldiqlari bu bosqichda tasdiqlanmagan; mavjud yozuvlar o‘zgarmaydi.',
        'period':'Hisobot davri', 'asof':'Hisob sanasi', 'purchase_unchanged':'Haqiqiy xaridlar bazadan olinadi, qo‘shimcha kirim yaratilmaydi',
        'month_only':'Hozircha faqat 2026-yil noyabr integratsiya sinovi yoqilgan.',
    },
    'uz-Cyrl': {
        'title':'Ойни ёпиш', 'subtitle':'Ноябрь 2026 · тайёргарлик ва назорат',
        'readonly':'ТЕСТ · Фақат кўриш', 'blocked':'Ҳақиқий ёпиш блокланган',
        'summary':'Умумий ҳисоб', 'stocks':'Маҳсулот қолдиқлари', 'sources':'Ҳаракатлар', 'close':'Ёпишга тайёргарлик',
        'total_wheat':'Жами харид қилинган буғдой', 'purchases':'Харидлар сони',
        'products':'Текширилган маҳсулотлар', 'total_stock':'Тайёр маҳсулотлар қолдиғи',
        'wheat_note':'Бу жами харид. Ҳозирча ишлатилган буғдой ва физик қолдиқ киритилмаган. РОПга ўтказилган буғдой чегирилмайди.',
        'stock_note':'Ҳисобий қолдиқ ERP билан солиштирилди. Бу физик саноқ тасдиқланганини билдирмайди.',
        'history_note':'07–16 ноябрда қопланган тайёр ун ҳисобда қолади; 16 ноябрдаги Сара кунлик кирими ҳам сақланади. Бункер уни ҳисобланмайди.',
        'product':'Маҳсулот', 'calculated':'Ҳисобий қолдиқ, кг', 'erp':'ERP қолдиқ, кг',
        'diff':'Фарқ, кг', 'bags25':'25 кг қоп', 'bags50':'50 кг қоп',
        'opening':'Бошланғич қолдиқ', 'production':'Ишлаб чиқариш', 'packed':'Қопланган тайёр ун',
        'daily':'Кунлик кирим', 'adjust':'Тузатиш (+/−)', 'sales':'Фаол сотувлар',
        'stock_pass':'ERP ҳисоби билан мос', 'stock_check':'Ҳисоб фарқини текшириш керак',
        'not_comparable':'Тарихий кесим — жорий ERP билан бевосита таққосланмайди',
        'step1':'Патоқ тўхтагани ва сўнгги ёзув тасдиқлансин',
        'step2':'Буғдойнинг ҳақиқий физик қолдиғи саналсин',
        'step3':'Ишлатилган буғдой алоҳида тасдиқлансин',
        'step4':'9 та маҳсулот физик қолдиғи қоплар кесимида саналсин',
        'step5':'Қарзлар, касса, банк, тўлов ва бекор қилишлар текширилсин',
        'step6':'Ой тугасин, backup ва якуний аудит тасдиқлансин',
        'not_yet':'Ҳали тасдиқланмаган', 'disabled':'Ойни ҳақиқий ёпиш (ҳозир блокланган)',
        'old_adjustment':'Эски сотилган маҳсулотга тегишли 63 250 кг бошланғич қолдиқ ва тескари тузатишлар сақланади; уларни қайта сотувга айлантирмаймиз.',
        'sara':'Сара 24.11: 500×50 кг + 454×25 кг = 36 350 кг (бир марта)',
        'sara_issue':'Сара 24.11 киримини алоҳида текшириш керак',
        'findings':'Текширишга чиқарилган бандлар', 'nothing':'Қўшимча фарқ аниқланмади',
        'v8':'V8 асосидаги ўқиш аудити', 'no_finance':'Қарз ва касса қолдиқлари бу босқичда тасдиқланмаган; мавжуд ёзувлар ўзгармайди.',
        'period':'Ҳисобот даври', 'asof':'Ҳисоб санаси', 'purchase_unchanged':'Ҳақиқий харидлар базадан олинади, қўшимча кирим яратилмайди',
        'month_only':'Ҳозирча фақат 2026 йил ноябрь интеграция синови ёқилган.',
    }
}
PRODUCT_CYRL = {'Sara':'Сара','Yevro':'Евро','Zar Bug‘doy':'Зар Буғдой','Robiya':'Робия',
                '1-nav un':'1-нав ун','Qora un':'Қора ун','Kepak':'Кепак',
                'Muchka':'Мучка','Telashka atxod':'Телашка атход'}


def format_kg(value):
    if value is None:
        return '—'
    return f'{Decimal(str(value)):,.0f}'.replace(',', ' ')


def build_preview(database_path, cutoff):
    """No app.db() connection, no PRAGMA migrations, never touches production files."""
    if not Path(database_path).is_file():
        raise RuntimeError('MONTH_CLOSE_SOURCE_DATABASE_NOT_FOUND')
    uri=Path(database_path).resolve().as_uri()+'?mode=ro'
    conn=sqlite3.connect(uri, uri=True, timeout=8)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA busy_timeout=8000')
        conn.execute('BEGIN')  # consistent reader snapshot
        result=summarize(conn, cutoff=cutoff, local=False)
        result['wheat_physical_remaining_kg']=None
        result['wheat_consumed_kg']=None
        result['active_patoq_closed']=False
        result['final_month_closed']=False
        return result
    finally:
        conn.close()


def _resolve_preview_database(database_path):
    """Resolve only the known V9 release fallback. No global ERP DB changes.

    A supplied existing DB (including isolated HTTP test fixtures) is honored.
    An absent explicit/custom path always fails closed. Only the exact
    default release path may fall back to the known parent production DB.
    """
    configured = Path(database_path).resolve()
    if configured.is_file():
        return str(configured)
    release_dir = Path(__file__).resolve().parent
    expected_fallback = (release_dir / 'tortkuldon.db').resolve()
    production_root_db = (release_dir.parent / 'tortkuldon.db').resolve()
    if (configured == expected_fallback
            and release_dir.name == 'release-rop-v2-20261109'
            and release_dir.parent.name == 'tortkoldon'
            and production_root_db.is_file()):
        return str(production_root_db)
    raise RuntimeError('MONTH_CLOSE_SOURCE_DATABASE_NOT_FOUND')


def register_month_close_preview(app, login_required, current_user, database_path):
    """Called once, after app.py's existing routes; only one GET endpoint is registered."""
    if 'month_close_preview' in app.view_functions:
        raise RuntimeError('MONTH_CLOSE_ROUTE_ALREADY_REGISTERED')

    @app.get('/oyni-yopish')
    @login_required
    def month_close_preview():
        user=current_user()
        if not user or user['role'] not in ('buxgalter', 'rahbar'):
            abort(403)
        requested_month=request.args.get('month', '2026-11')
        if not re.fullmatch(r'2026-11', requested_month):
            abort(400, description='MONTH_CLOSE_V9_NOVEMBER_ONLY')
        tab=request.args.get('tab', 'summary')
        if tab not in ('summary','stocks','sources','close'):
            abort(400, description='MONTH_CLOSE_BAD_TAB')
        cutoff=min(datetime.now(ZoneInfo('Asia/Tashkent')).date(),date(2026,11,30))
        if cutoff<date(2026,11,1):
            abort(400,description='MONTH_NOT_STARTED')
        try:
            report=build_preview(_resolve_preview_database(database_path), cutoff)
        except (sqlite3.Error, ValueError, RuntimeError):
            # Do not expose private paths, queries or system internals to clients.
            app.logger.exception('V9_PREVIEW_READ_ONLY_ERROR')
            abort(503,description='Oylik nazorat hozircha ochilmadi; bazaga yozilmadi.')
        language='uz-Cyrl' if session.get('ui_language')=='uz-Cyrl' else 'uz-Latn'
        labels=LABELS[language]
        stock_total=sum((qty(p['calculated_kg']) for p in report['products']),Decimal('0'))
        response=make_response(render_template('dc_month_close_preview.html',
            T=labels, report=report, tab=tab, stock_total=format_kg(stock_total),
            fmtkg=format_kg, language=language, product_cyrl=PRODUCT_CYRL,
            month='2026-11', asof=cutoff.strftime('%d.%m.%Y')))
        response.headers['Cache-Control']='private, no-store'
        response.headers['X-Robots-Tag']='noindex, nofollow'
        return response


# DC_USED_WHEAT_V1_EXTENSION_20261128_START
# The original close route and v8 engine remain unchanged; real close stays OFF.
_dc_original_month_close_build_preview = build_preview
_dc_original_month_close_register = register_month_close_preview

def build_preview(database_path, cutoff):
    from decimal import Decimal as _decimal
    from dc_month_wheat_usage import read_preview as _read_wheat_usage, kg as _wheat_kg
    _report = _dc_original_month_close_build_preview(database_path, cutoff)
    _usage = _read_wheat_usage(database_path, cutoff)
    _purchased = _decimal(str(_report['wheat_purchase_asof_kg']))
    if _purchased != _decimal(_usage['purchases_grams']) / 1000:
        raise RuntimeError('MONTH_CLOSE_PURCHASE_SOURCE_MISMATCH_STOP')
    _report['wheat_consumed_kg'] = _wheat_kg(_usage['used_grams'])
    _report['wheat_calculated_remaining_kg'] = _wheat_kg(_usage['remaining_grams'])
    _report['wheat_usage_count'] = _usage['count']
    # Not physical stock; never override the original month close guards.
    _report['wheat_physical_remaining_kg'] = None
    _report['final_month_closed'] = False
    _report['month_close_permitted'] = False
    return _report

def register_month_close_preview(app, login_required, current_user, database_path):
    _dc_original_month_close_register(app, login_required, current_user, database_path)
    from dc_month_wheat_usage import register_used_wheat as _register_used_wheat
    _register_used_wheat(app, login_required, current_user, database_path, _resolve_preview_database)
# DC_USED_WHEAT_V1_EXTENSION_20261128_END
