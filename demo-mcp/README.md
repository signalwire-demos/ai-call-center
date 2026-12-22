# DemoShop: bundled MCP gateway demo

This directory ships an MCP Gateway with a small e-commerce backend
(SQLite, seeded data) so the call center's **External Tools** feature
demos out of the box without any external setup.

After `docker-compose up`, the AI specialists already have these tools
available mid-call:

| Tool | What it does |
|---|---|
| `mcp_demoshop_find_customer_by_phone` | Customer lookup by caller-ID. |
| `mcp_demoshop_get_order` | Full order detail by order ID. |
| `mcp_demoshop_list_recent_orders` | A customer's recent order history. |
| `mcp_demoshop_track_shipment` | Synthetic carrier tracking timeline. |
| `mcp_demoshop_start_return` | Open an RMA against an order (writes to DB). |
| `mcp_demoshop_list_products` | The catalog: prices, stock and the best seller. |
| `mcp_demoshop_find_product` | One product by name: price, stock, whether we carry it. |
| `mcp_demoshop_check_inventory` | Stock level for a SKU (sales calls). |

## Demo customers (preloaded)

The seed script writes these on first boot:

```
+15551234567  Eric Sample     (platinum)  3 orders incl. one in transit
+15555678901  Alice Demo      (gold)      3 orders incl. one returned
+15558675309  Jenny Tutone    (standard)  1 delivered order
+15550100100  Test Caller     (standard)  1 in-transit order
+15552223344  Rita Returner   (gold)      1 pending order, 1 prior return
```

If your inbound test call doesn't come from one of these numbers, the AI
won't find a match and will ask for an order number instead, which it
can look up directly with `get_order`.

## Configuration

Defaults in `docker-compose.yml`. Override via your `.env`:

```env
DEMO_MCP_USER=demo
DEMO_MCP_PASSWORD=demo
```

The gateway runs on port 8100 inside the docker network at hostname
`demo-mcp-gateway`. Other services reach it via
`http://demo-mcp-gateway:8100`. It is **not exposed to the host**: the
gateway has no `ports:` mapping by design.

The first migration after install seeds an `McpGatewayConfig` row in
the backend pointing at this URL with the env credentials, bound to
the sales-ai and support-ai agents. You can edit, delete, rebind or
disable it from the **Settings > External Tools** admin tab; the
migration only seeds when no other gateways exist, so your changes
won't be undone on the next migration run.

## Replacing it for production

MCP Gateway is built for you to bring your own. Two paths:

1. **Add another gateway** in the External Tools admin tab pointing at
   your real MCP gateway (Salesforce, Zendesk, internal services or
   anything else). Bind it to the agents that should see those tools.
   DemoShop can stay on for the dev/test environment, or you can
   disable or delete it.

2. **Replace DemoShop in place**: edit `demo-mcp/shop_mcp_server.py`
   to expose your own functions as MCP tools, edit
   `gateway-config.json` if you want to mount additional MCP servers,
   rebuild (`docker-compose up -d --build demo-mcp-gateway`). The
   admin row keeps pointing at the same URL.

For Salesforce specifically: wrap your existing
`simple_salesforce`-based client in `@mcp.tool()` decorators using the
same pattern as `shop_mcp_server.py`.

## Files

```
demo-mcp/
├── Dockerfile             # python:3.11-slim + mcp + signalwire[mcp-gateway]
├── requirements.txt
├── shop_seed.py           # creates and populates shop.db (idempotent, or --force)
├── shop_mcp_server.py     # the MCP server (eight @mcp.tool() functions)
├── shop_admin.py          # hosted-demo-only reset listener (:8101)
├── gateway-config.json    # config for the SDK's mcp-gateway CLI
├── entrypoint.sh          # seed-then-launch
└── README.md
```

DB lives at `/data/shop.db` inside the container, backed by the
`demo_mcp_data` named volume so seeded edits survive container
restarts.

## Resetting the shop data

`start_return` writes (it inserts an RMA row and flips the order to
`returned`), so a shop that's been demoed a few times drifts from its
seed state. Three ways back:

```bash
# In place, keeping the container up (safe mid-call: one transaction):
docker-compose exec demo-mcp-gateway python3 /app/shop_seed.py --force

# Or drop the volume and let first-boot seeding rerun:
docker-compose down -v      # drops every volume, including Postgres
docker volume rm signalwire-call-center_demo_mcp_data
```

A `--force` reseed also refreshes the relative order dates ("shipped 3
days ago" stays 3 days ago instead of aging with the volume).

**On the hosted demo this is automatic.** Because every visitor shares
this one shop DB, the hosted deployment's nightly reset job POSTs
`/internal/shop-reset` to `shop_admin.py` on port 8101 after the
workspace GC, so each day starts from seed state. That listener binds
only when `TENANCY_MODE`/`DEMO_MODE=true`; on a clone-and-own install
it never opens a socket, and your shop data is yours to keep.
`demo-reset.sh shop` runs just that step by hand.
