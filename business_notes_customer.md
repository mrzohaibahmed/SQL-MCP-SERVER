# Business notes: customer_demo

Demo database of an electronics retailer with customer support, built by
`create_customer_db.py`. It covers customers, orders and support tickets from
January 2025 to the end of November 2026. Amounts are in USD.

## Tables at a glance

| Table | One row per | Key columns |
|---|---|---|
| `regions` | sales region | `name`, `country` |
| `customers` | customer account | `segment`, `status`, `signup_date`, `churned_date`, `region_id` |
| `products` | product | `category`, `unit_price` (current list price) |
| `orders` | order | `order_date`, `status`, `total_amount` (after discount) |
| `order_items` | product line in an order | `quantity`, `unit_price` (price charged at the time) |
| `agents` | support agent | `team` (billing / technical / general) |
| `tickets` | support ticket | `category`, `priority`, `status`, `created_at`, `first_response_at`, `resolved_at`, `satisfaction_score` |
| `ticket_messages` | message in a ticket thread | `sender` (customer / agent), `sent_at` |

Views: `customer_summary` (orders and lifetime revenue per customer) and
`ticket_overview` (tickets with agent name and response/resolution hours).

## Sales metrics

- **Revenue** = `SUM(orders.total_amount)` for orders whose status is **not**
  `cancelled` or `refunded`.
- **Order count** = distinct orders with the same filter.
- **Average order value (AOV)** = revenue / order count.
- **Units sold** = `SUM(order_items.quantity)` on non-cancelled, non-refunded orders.
- **Product revenue** = `SUM(order_items.quantity * order_items.unit_price)`. It is
  before the order-level discount, so it adds up to slightly more than revenue.
- Order status meaning: `pending` (placed, unpaid), `paid`, `shipped`, `delivered`,
  `cancelled` (never fulfilled), `refunded` (money returned).

## Customer metrics

- **Active customers** = `customers.status = 'active'`.
- **Churned customers** = `status = 'churned'`; `churned_date` says when.
- **New customers in a period** = by `signup_date`.
- **Segments**: `consumer`, `small_business`, `enterprise`. `company` is NULL for consumers.
- Customer name = `CONCAT(first_name, ' ', last_name)`.

## Support metrics

- **Open backlog** = tickets with `status IN ('open', 'pending')`.
- **Resolved tickets** = `status IN ('resolved', 'closed')`; both have `resolved_at`.
- **First response time** = hours from `created_at` to `first_response_at`. Ignore
  tickets where `first_response_at` is NULL (no reply yet).
- **Resolution time** = hours from `created_at` to `resolved_at`.
- **CSAT** = average `satisfaction_score` (1 to 5) over tickets that have one. Also
  report how many tickets were rated. "Satisfied" means a score of 4 or 5.
- **SLA targets for first response**: urgent 1 h, high 4 h, medium 24 h, low 48 h.
- A ticket with `agent_id` NULL is **unassigned**.

## Dates

- Order date: `orders.order_date`. Ticket date: `tickets.created_at`.
- Use half-open ranges, e.g. `order_date >= '2026-10-01' AND order_date < '2026-11-01'`.
- "Last month" means November 2026 (the data ends on 2026-11-30).
- Weeks start on Monday.
