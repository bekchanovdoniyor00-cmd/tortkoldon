"""New-only DonControl invoice group serials (no legacy invoice updates).

MAPPING exists only for invoices created AFTER the rollout. Legacy invoice IDs
without mapping keep their historical U-/M- presentation unchanged.

A worker multi-product batch MUST belong to exactly one group. Splitting one
payment-bearing batch across invoices would require new debt/cash accounting
rules and is deliberately not done implicitly.
"""

GROUP_PRODUCTS = {
    'UU': frozenset(('Sara', 'Yevro', 'Zar Bug\u2018doy', 'Robiya')),
    'MK': frozenset(('Kepak',)),
    'MM': frozenset(('Muchka',)),
    'MQ': frozenset(('Qora un',)),
    'MT': frozenset(('Telashka atxod',)),
}

SCHEMA = """CREATE TABLE dc_invoice_group_numbers (
    invoice_id INTEGER PRIMARY KEY REFERENCES invoices(id),
    month_key TEXT NOT NULL,
    group_code TEXT NOT NULL CHECK(group_code IN ('UU','MK','MM','MQ','MT')),
    serial INTEGER NOT NULL CHECK(serial > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(month_key,group_code,serial)
)"""


def group_for_product(product):
    matches = [prefix for prefix, names in GROUP_PRODUCTS.items() if product in names]
    if len(matches) != 1:
        raise ValueError('Nakladnoy guruhi aniqlanmadi: ' + str(product))
    return matches[0]


def require_one_group(products):
    groups = {group_for_product(product) for product in products}
    if not groups:
        raise ValueError('Nakladnoy uchun mahsulot tanlanmagan.')
    if len(groups) != 1:
        raise ValueError(
            "Turli guruhlarni bitta nakladnoyga kiritib bo'lmaydi (" +
            ', '.join(sorted(groups)) +
            "). Har bir guruhni alohida sotuv sifatida saqlang. Hech narsa saqlanmadi."
        )
    return next(iter(groups))


def allocate_new_invoice(con, invoice_id, sale_id, product, month_key):
    """Called exactly once after INSERT INTO invoices, within BEGIN IMMEDIATE."""
    if not con.in_transaction:
        raise RuntimeError('Nakladnoy raqamlash uchun tranzaksiya boshlanmagan.')
    inv = con.execute(
        'SELECT id, sale_id, month_key FROM invoices WHERE id=?', (invoice_id,)
    ).fetchone()
    sale = con.execute(
        'SELECT id, user_id, product FROM sales WHERE id=?', (sale_id,)
    ).fetchone()
    if (inv is None or sale is None or inv['sale_id'] != sale_id or
            inv['month_key'] != month_key or sale['product'] != product):
        raise ValueError('Nakladnoy va sotuv bog\u2018lanishi mos emas.')
    prefix = group_for_product(product)
    if sale['user_id'] == 3 and prefix != 'UU':
        raise ValueError('Umid nakladnoyi mahsulot guruhi xato.')
    if sale['user_id'] == 4 and prefix == 'UU':
        raise ValueError('Maxmud nakladnoyi mahsulot guruhi xato.')
    if sale['user_id'] not in (3, 4):
        raise ValueError('Nakladnoy uchun xodim IDsi aniqlanmadi.')
    batch = con.execute(
        'SELECT batch_id FROM worker_sale_batch_items WHERE sale_id=?',
        (sale_id,)
    ).fetchone()
    if batch:
        products = [r['product'] for r in con.execute('''
            SELECT s.product FROM worker_sale_batch_items bi
            JOIN sales s ON s.id=bi.sale_id WHERE bi.batch_id=?
        ''', (batch['batch_id'],))]
        if require_one_group(products) != prefix:
            raise ValueError('Nakladnoy guruhi batchga mos emas.')
    existing = con.execute(
        'SELECT 1 FROM dc_invoice_group_numbers WHERE invoice_id=?',
        (invoice_id,)
    ).fetchone()
    if existing:
        raise ValueError('Bu nakladnoyga yangi raqam oldin berilgan.')
    serial = con.execute('''
        SELECT COALESCE(MAX(serial), 0)+1
        FROM dc_invoice_group_numbers WHERE group_code=? AND month_key=?
    ''', (prefix, month_key)).fetchone()[0]
    con.execute('''
        INSERT INTO dc_invoice_group_numbers(invoice_id,month_key,group_code,serial)
        VALUES(?,?,?,?)
    ''', (invoice_id, month_key, prefix, serial))
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dc_patoq_closes'").fetchone() and con.execute('SELECT 1 FROM dc_patoq_closes LIMIT 1').fetchone():
        period = con.execute("SELECT id FROM dc_patoq_periods WHERE status='OPEN'").fetchone()
        binding = con.execute("SELECT period_id FROM dc_patoq_bindings WHERE table_name='invoices' AND row_key=json_array(?)", (invoice_id,)).fetchone()
        if period is None or binding is None or period[0] != binding[0]:
            raise ValueError('PATOQ_INVOICE_BINDING_MISMATCH')
        serial = con.execute('SELECT COALESCE(MAX(serial),0)+1 FROM dc_patoq_invoice_numbers WHERE period_id=? AND group_code=?',(period[0],prefix)).fetchone()[0]
        con.execute('INSERT INTO dc_patoq_invoice_numbers VALUES(?,?,?,?)',(invoice_id,period[0],prefix,serial))
    return f'{prefix}-{serial:03d}'


def new_invoice_label(con, invoice_id):
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dc_patoq_invoice_numbers'").fetchone():
        patoq = con.execute('SELECT group_code,serial FROM dc_patoq_invoice_numbers WHERE invoice_id=?',(invoice_id,)).fetchone()
        if patoq:
            return f"{patoq['group_code']}-{patoq['serial']:03d}"
    row = con.execute('''
        SELECT g.group_code, g.serial, g.month_key, i.month_key AS invoice_month
        FROM dc_invoice_group_numbers g
        JOIN invoices i ON i.id=g.invoice_id
        WHERE g.invoice_id=?
    ''', (int(invoice_id),)).fetchone()
    if row is None:
        return None  # Old invoice: original U-/M- logic will be used.
    if row['month_key'] != row['invoice_month']:
        raise ValueError('Nakladnoy oy/raqam mosligi buzilgan.')
    return f"{row['group_code']}-{row['serial']:03d}"


def enforce_new_invoice_group(con, invoice_id, proposal):
    """Do not allow edits to silently move newly numbered invoices between groups."""
    row = con.execute(
        'SELECT group_code FROM dc_invoice_group_numbers WHERE invoice_id=?',
        (invoice_id,)
    ).fetchone()
    if row is None:
        return  # Legacy invoice editor stays as-is.
    group = require_one_group(item['product'] for item in proposal['lines'])
    if group != row['group_code']:
        raise ValueError('Yangi nakladnoyni boshqa guruhga o\u2018tkazib bo\u2018lmaydi.')
