# Business notes

Claude reads this file through the `get_business_notes` tool before answering
business questions. Write down how *your* business defines its numbers, so
Claude doesn't have to guess. Replace the examples below with your own rules.

## Metric definitions

- **Revenue** = `SUM(orders.total_amount)`. Always exclude cancelled orders
  (`orders.status <> 'cancelled'`).
- **Order count** = number of distinct `orders.order_id`, excluding cancelled
  orders unless the question asks about cancellations.
- **Average order value (AOV)** = revenue / order count.
- **Units sold** = `SUM(order_items.quantity)` for non-cancelled orders.
- **Top customers** = customers ranked by revenue (as defined above), not by
  number of orders.

## Dates and periods

- The order date is `orders.order_date`. Use it for "in October", "last month",
  and so on.
- Use half-open ranges: `order_date >= '2026-10-01' AND order_date < '2026-11-01'`.
  This catches orders placed late on the last day of the month.
- Our fiscal year runs January to December. Weeks start on Monday.

## Order statuses

| status      | meaning                                    | counts as revenue? |
|-------------|--------------------------------------------|--------------------|
| `pending`   | placed, not yet paid or shipped            | yes                |
| `shipped`   | paid and on its way                        | yes                |
| `completed` | delivered                                  | yes                |
| `cancelled` | cancelled by the customer or by us         | **no**             |

## Table guide

- `customers`: one row per customer. `name` is the company name.
- `orders`: one row per order. `total_amount` already includes every line item.
- `order_items`: one row per product per order. `line_total = quantity * unit_price`.
- `products`: product catalog. `category` groups products for reporting.

## Reporting conventions

- Show money in Pakistani Rupees (PKR) with two decimals, e.g. `PKR 1,250,000.00`.
  All amounts in the database are already in PKR: don't convert them.
- When a question is ambiguous (e.g. "best customers"), state the definition
  you used.
- Don't show customer email addresses unless asked.
