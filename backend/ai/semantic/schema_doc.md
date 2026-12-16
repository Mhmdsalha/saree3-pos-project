# Semantic layer: FlowPOS (SQLite)

> The only layer the AI sees (Text-to-SQL, forecasting, anomaly detection).
> Defined in `alembic/versions/0003_ai_semantic_views.py`. Change a view only through a new migration.
> A migration that rebuilds a table used here (`batch_alter_table`) must drop the views first and recreate them after.

## Rules for the model

- **Engine: SQLite.** Use `date()`, `strftime()`, `julianday()`. No `AT TIME ZONE`, `ILIKE` or `::date`.
- **Dates:** `*_date` columns hold the store's **local** date (`YYYY-MM-DD`), already computed with daylight saving.
  Use them for day, week and month questions. `*_utc` columns are for ordering only.
- **Hour of day:** `local_hour(created_at_utc)` gives the store's local hour (0 to 23). Never use `strftime('%H')` on a UTC column.
- `weekday`: 0 = Sunday … 5 = Friday, 6 = Saturday. "This week" means Saturday through Friday.
- **"Today":** use the parameter `:today`, the store's local date. `'now'` and `CURRENT_DATE` are UTC and are rejected.
- **Periods are given as parameters** (local dates, `YYYY-MM-DD`). Use them instead of computing week or month starts:
  `:yesterday`, `:week_start` (this Saturday), `:last_week_start` and `:last_week_end`, `:month_start`,
  `:last_month_start` and `:last_month_end`, `:year_start`. This week: `sold_date BETWEEN :week_start AND :today`.
  Last week: `sold_date BETWEEN :last_week_start AND :last_week_end`. Never use `strftime('%w')` arithmetic for this.
- **Dialects:** questions are often in spoken Arabic (Levantine, Gulf, Egyptian) and with spelling mistakes. Read them by
  meaning: شو / ايش / إيش / وش / ايه = what; قديش / أديش / كام / كم = how much or how many; وين = where; مين = who;
  ليش = why; هالشهر / هذا الشهر = this month; هالأسبوع / هالجمعة = this week; اليوم / هاليوم = today;
  مبارح / امبارح / أمس = yesterday; الشهر الماضي / الشهر اللي فات / الشهر الفائت = last month; بعنا / بعت / انباع = sold;
  رجّع / رجع / رجّعوا / ارجاع / مرتجع = a return (`v_returns`), even when the question says رجّع فاتورة;
  ألغى / لغى / اتلغت / انلغت / ملغية = a cancellation (`v_invoices.is_cancelled`). Returns and cancellations are never the same thing;
  زباين / زبائن = customers; مصاري / فلوس = money; دين / ديون / عليه = unpaid debt;
  أكثر / أكتر / اكثر = most; أقل / أقلّ = least; خلص / نفد / مخلص = out of stock. Never refuse a question only because of its wording.
- **Names:** people write Arabic names in several ways. Compare every product, category, supplier, customer or cashier name
  with `ar()` on both sides, never with a plain `=`: `ar(category) LIKE '%' || ar('المشروبات') || '%'`.
- **Kinds of products** (قهوة، رز، حليب، دجاج) are usually words in `product_name`; categories are broad groups such as drinks or
  dairy. When a question names a kind, match both: `(ar(product_name) LIKE '%' || ar('قهوة') || '%' OR ar(category) LIKE '%' || ar('قهوة') || '%')`.
- **Cancelled invoices** are excluded everywhere except `v_invoices` (`is_cancelled = 1`) and `v_daily_sales.cancelled_count`.
- **Money** is in the store currency (`store_profiles.currency`). `final_total` is after discount, `net_total` after returns.
- **Rows are not documents:** `v_sales_lines`, `v_returns`, `v_purchase_lines` and `v_stock_movements` have one row per product.
  Count invoices, returns or cancellations with `COUNT(DISTINCT invoice_id)` (or `return_id`, `purchase_id`, `reference_id`), and
  never sum an invoice total after joining to them.
- **Booleans** are `0` or `1`.
- **Never** query base tables. The views hold no passwords, tokens or phone numbers.
- Always add `LIMIT` (at most 500) to queries that return rows.

## Views

### `v_sales_lines`: one row per product sold
| Column | Meaning |
|---|---|
| line_id, invoice_id | line and invoice IDs |
| sold_date, sold_at_utc, weekday | local sale date, UTC time, day of week |
| product_id, product_name, barcode, category_id, category, unit, is_weighted | the product |
| qty, returned_qty, net_qty | quantity sold, quantity returned later, the difference |
| unit_price, line_total | price at the time of sale, line total **before** the invoice discount |
| current_unit_cost | the product's **current** cost (an approximation for margin) |
| cashier_id, cashier_name, customer_id, payment_method (cash/card/digital), is_paid | |

### `v_invoices`: one row per invoice, cancelled ones included
invoice_id, sold_date, created_at_utc, cashier_id, cashier_name, customer_id, customer_name, payment_method,
gross_total (before discount), discount, final_total, returned_amount, net_total, is_paid, is_cancelled,
cancelled_at_utc, cancelled_by (a user ID; for the name use `user_name` of the `sale_cancel` rows in `v_stock_movements`,
where `reference_id` is the invoice), cancel_reason, lines_count.

### `v_returns`: one row per returned product
return_id, return_date, returned_at_utc, invoice_id, sold_date, days_after_sale, product_id, product_name, qty,
refund_amount (after the proportional discount), refund_method (cash/card/digital), reason,
cashier_id, cashier_name (who processed the return), sold_by_cashier_id (who made the sale).
Returns recorded before the hardening release were refunded at the full line price.

### `v_stock`: current stock of active products
product_id, product_name, barcode, category, default_supplier, unit, is_weighted, stock, min_stock, unit_cost,
unit_price, margin_pct, stock_value_cost, stock_status (`out`/`low`/`ok`), nearest_expiry_date (earliest batch still
in stock, otherwise the product's own expiry date).

### `v_product_daily_sales`: product × day, the basis for forecasting
product_id, product_name, category, sold_date, qty_sold, net_qty_sold, revenue, invoices_count.
Days with no sales **have no row**: fill them with zero before averaging. A zero can also mean the product was out of
stock, so check `balance_after` in `v_stock_movements`.

### `v_daily_sales`: one row per day with any sale, return or cancellation
sold_date, invoices_count, gross_sales, discounts, sales_total, unpaid_total, returns_total (by **return** date),
net_sales, cancelled_count (by the date of the cancelled invoice).

### `v_customer_debts`: outstanding credit balances
customer_id (null when the invoice had a name but no phone), customer_name, unpaid_invoices, debt, oldest_unpaid_date.

### `v_stock_movements`: the stock ledger
movement_id, movement_date, created_at_utc, product_id, product_name, movement_type, qty_delta (signed),
balance_after (running total), unit_cost, reference_type, reference_id, user_id, user_name, reason (free text).

| movement_type | meaning | sign |
|---|---|---|
| opening_balance | opening stock, including the balance computed when the system was upgraded | + |
| purchase | confirmed purchase (reference_type=purchase) | + |
| sale | sale (reference_type=invoice) | − |
| sale_return | customer return (reference_type=return) | + |
| sale_cancel | cancelled invoice (reference_type=invoice) | + |
| adjustment_in / adjustment_out | manual edit or stock count | + / − |
| writeoff | damaged or expired | − |

### `v_purchase_lines`: lines of confirmed purchases
purchase_id, purchase_date (as typed from the supplier invoice), received_date (when stock was added),
supplier_invoice_number, supplier_id, supplier_name, product_id, product_name, qty, unit_cost, line_total, expiry_date.

## Invariants (covered by tests)

- `SUM(qty_delta)` per product in `v_stock_movements` equals `stock`. Also checked by `GET /inventory/ledger-check`.
- `SUM(line_total)` per invoice in `v_sales_lines` equals `gross_total` in `v_invoices`.

## Example questions

```sql
-- Top 10 products this month (:today is the store's local date)
SELECT product_name, SUM(qty) AS qty, ROUND(SUM(line_total), 2) AS revenue
FROM v_sales_lines WHERE sold_date BETWEEN :month_start AND :today
GROUP BY product_id, product_name ORDER BY revenue DESC LIMIT 10;

-- Products that run out within 7 days at the average of the last 28 days
SELECT s.product_name, s.stock, ROUND(SUM(d.qty_sold) / 28.0, 2) AS avg_daily,
       ROUND(s.stock / (SUM(d.qty_sold) / 28.0), 1) AS days_left
FROM v_stock s JOIN v_product_daily_sales d ON d.product_id = s.product_id
WHERE d.sold_date >= date(:today, '-28 day')
GROUP BY s.product_id, s.product_name, s.stock HAVING days_left < 7 ORDER BY days_left LIMIT 50;
```

## Read-only access (phase 5)

`services/ai_query.py` runs the model's SQL on a separate `mode=ro` connection. It rejects any base table name, allows only
the columns the views read and a list of functions, and limits time, memory and rows. The sections "Rules for the model",
"Views" and "Example questions" above are sent to the model as they are, so keep them short and free of store data.
