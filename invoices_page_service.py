"""Read-only invoice archive page; original SQL, ordering and template preserved."""


def render_invoices_page(*, INVOICE_GROUPS, db, paginate_rows, render_template, request):
    search=request.args.get('q','').strip()[:100]
    search_conditions="""(
        instr(lower(COALESCE(CAST(i.issued_date AS TEXT),'')),lower(?))>0 OR
        instr(lower(substr(business_date_key(i.issued_date),9,2)||'.'||
            substr(business_date_key(i.issued_date),6,2)||'.'||
            substr(business_date_key(i.issued_date),1,4)),lower(?))>0 OR
        instr(lower(CASE s.product
            WHEN 'Robiya' THEN 'Oliy nav un'
            WHEN 'Sara' THEN '1-nav un'
            WHEN 'Yevro' THEN '1-nav un'
            WHEN 'Zar Bug‘doy' THEN '1-nav un'
            WHEN 'Telashka atxod' THEN 'Teleshka atxod'
            ELSE s.product END),lower(?))>0 OR
        instr(lower(COALESCE(s.customer,'')),lower(?))>0 OR
        instr(lower(COALESCE(s.customer_phone,'')),lower(?))>0 OR
        instr(lower(COALESCE(s.product,'')),lower(?))>0 OR
        instr(printf('%.2f',COALESCE(s.qty_kg,0)),lower(?))>0 OR
        instr(CAST(i.number AS TEXT),?)>0 OR
        (NOT EXISTS (SELECT 1 FROM dc_invoice_group_numbers g0 WHERE g0.invoice_id=i.id) AND s.user_id IN (3,4) AND instr(lower(
           (CASE s.user_id WHEN 3 THEN 'U-' WHEN 4 THEN 'M-' END) ||
             printf('%03d', (SELECT COUNT(*) FROM invoices j
                    JOIN sales sj ON sj.id=j.sale_id
                    WHERE sj.user_id=s.user_id AND j.month_key=i.month_key AND j.id<=i.id))
           ), lower(?))>0) OR
        EXISTS (SELECT 1 FROM dc_invoice_group_numbers g
            WHERE g.invoice_id=i.id AND instr(lower(g.group_code || '-' ||
                printf('%03d',g.serial)),lower(?))>0)
    )"""
    search_params=(search,)*10
    with db() as con:
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dc_patoq_invoice_numbers'").fetchone():
            search_conditions=search_conditions.replace("g.group_code || '-' ||\n                printf('%03d',g.serial)","COALESCE((SELECT p.group_code || '-' || printf('%03d',p.serial) FROM dc_patoq_invoice_numbers p WHERE p.invoice_id=i.id), g.group_code || '-' || printf('%03d',g.serial))")
        rows,pagination=paginate_rows(
            con,
            f"""SELECT i.*, s.customer, s.customer_phone, s.product, s.qty_kg
                FROM invoices i JOIN sales s ON s.id=i.sale_id
                WHERE {search_conditions}
                ORDER BY business_date_key(i.issued_date) DESC, i.id DESC""",
            f"""SELECT COUNT(*) FROM invoices i JOIN sales s ON s.id=i.sale_id
                WHERE {search_conditions}""",
            search_params,
        )
    return render_template('invoices.html', rows=rows, groups=INVOICE_GROUPS,
        pagination=pagination,search=search)
