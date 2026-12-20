# ERPNext Moldova POS

Version **2.0**. Compatible with **Termina Agent 0.2**.

Frappe app that connects [POSNext](https://github.com/evghenin/POSNext) to a station agent. The agent talks to the fiscal device. ERPNext sends a protocol-neutral command and stores the agent's normalized result. Device-specific encoding (SmartOne, MCR, and others) lives in the agent.

The cashier stays in POSNext. This app turns shift open, sale, and shift close into commands for a station agent. The agent pulls commands from ERPNext and pushes the terminal result back. ERPNext does not open a connection to the device.

The integration is in active development. Follow-ups are listed in [TODO.md](TODO.md).

## Map

```text
erpnext_moldova_pos/
├── hooks.py                         overrides, scheduler, fixtures
├── api/
│   ├── pos_station.py               socket_login, pull_calls, push_result
│   ├── pos_fiscal_receipt.py        desk actions on POS Fiscal Receipt
│   ├── pos_service_receipt.py       cash deposit and collection during a shift
│   └── pos_tax.py                   tax lookup for a sale
├── overrides/pos_next/              POSNext methods wrapped with a POS Call
│   ├── get_pos_profiles.py
│   ├── create_opening_shift.py      open_shift
│   ├── submit_invoice.py            sale
│   ├── update_invoice.py
│   └── submit_closing_shift.py      close_shift
├── services/
│   ├── pos_call_service.py          create and claim a call
│   ├── pos_call_waiter.py           cashier poll until Completed or Failed
│   ├── pos_call_post_handler.py     write the terminal result back
│   ├── pos_command_payload.py       command body sent to the agent
│   ├── pos_station_auth.py          HMAC and service-user switch
│   ├── pos_station_service.py       station lookup
│   ├── pos_station_device_selector.py
│   ├── pos_call_timeout_watcher.py  scheduler: Pending/Sent → Timeout
│   ├── pos_fiscal_receipt_service.py  POS Fiscal Receipt: snapshot, reconcile
│   ├── pos_fiscal_receipt.py          PDF attached to POS Fiscal Receipt
│   ├── pos_service_receipt_service.py cash deposit, collection, drawer journals
│   ├── receipt_match.py             match list_shifts / receipts / get_receipt
│   ├── order_payments.py
│   └── mev_qr.py
├── fixtures/custom_field.json       POS Profile fields, Mode of Payment pos_method
└── moldova_pos/doctype/             documents below
```

Runtime: the cashier stays in POSNext. Overrides create documents. The agent only sees `api/pos_station.py`.

```mermaid
flowchart LR
  subgraph cashier [POSNext]
    Profile[get_pos_profiles]
    Open[create_opening_shift]
    Sale[submit_invoice]
    Close[submit_closing_shift]
  end

  subgraph app [erpnext_moldova_pos]
    Overrides[overrides/pos_next]
    Call[POS Call]
    Receipt[POS Fiscal Receipt]
    Waiter[pos_call_waiter]
    Post[pos_call_post_handler]
    Reconcile[pos_fiscal_receipt_service]
  end

  subgraph agent [Station agent]
    Pull[pull_calls]
    Device[Fiscal device]
    Push[push_result]
  end

  Profile --> Overrides
  Open --> Overrides
  Sale --> Overrides
  Close --> Overrides
  Overrides --> Call
  Sale --> Receipt
  Call --> Waiter
  Pull --> Call
  Pull --> Device
  Device --> Push
  Push --> Post
  Post --> Call
  Post --> Receipt
  Reconcile --> Call
  Waiter --> Open
  Waiter --> Sale
  Waiter --> Close
```

## Requirements

- ERPNext
- POSNext (`pos_next`)
- Termina Agent 0.2
- Python >= 3.10
- Bench

## How a sale reaches the terminal

POSNext methods below are overridden. If the POS Profile has no `pos_station`, the original POSNext method runs unchanged.

| POSNext method | Command | Cashier wait |
| --- | --- | --- |
| `pos_next.api.shifts.create_opening_shift` | `open_shift` | 30s |
| `pos_next.api.invoices.submit_invoice` | `sale` | 300s |
| `pos_next.api.shifts.submit_closing_shift` | `close_shift` | 90s |
| `pos_next.api.pos_profile.get_pos_profiles` | — | Profiles with `pos_app` = `POSNext` only |

Flow:

1. The override creates a **POS Call** (`Pending`) for the station on the POS Profile. After the request commits, ERP publishes `pos_call` to that station's service user. The event only names the call. The command body is taken with `pull_calls`.
2. The device is chosen from the station's device list. Current commands accept the `All-in-One` app role.
3. The cashier request polls until the call is `Completed` or `Failed`.
4. The station agent receives `pos_call` on the socket, or calls `pull_calls` when the socket is down. `pull_calls` marks the call `Sent`. The agent runs the command on the terminal, then calls `push_result`.
5. On success, the original POSNext method runs and the opening or closing shift is linked back to the call. A later close for the same station reuses a `close_shift` call that is still `Pending`, `Sent`, or `Completed` and has no closing shift linked. `Failed` starts a new call.
6. A scheduler job marks calls still `Pending` or `Sent` after 5 minutes as `Timeout`, except `sale`, which is published once more.

`POS Call` statuses: `Pending`, `Sent`, `Completed`, `Failed`, `Timeout`, `Canceled`.

A new call stays `Pending` until `pull_calls` claims it. The socket event is a wake-up, not delivery of the command. `pull_calls` keeps returning a `Sent` call until `push_result`. `push_result` is accepted from `Sent`. A repeat push for `Completed` or `Failed` returns `{ "duplicate": true }` and does not change the document. A `Timeout` is not published and is not returned. A `sale` still `Pending` or `Sent` after 5 minutes is published once more; its timer starts over.

Commands are `open_shift`, `close_shift`, `sale`, `cash_deposit`, `cash_withdrawal`, `list_shifts`, `list_shift_receipts`, and `get_receipt`. `open_shift` asks the station to report device state and carries opening cash. It does not name a device API. Amounts are currency units and quantities are counts. The station adapter encodes them for the device.

Offline invoices are rejected when a station is configured.

## Cash movements

During an open shift the cashier uses `api/pos_service_receipt.py`. A deposit or a collection creates a **POS Service Receipt** (`Unreconciled`) and a **POS Call** (`cash_deposit` or `cash_withdrawal`). The cashier waits 60 seconds. `data` is `{ "amount" }` and, for a withdrawal, `{ "reason": "collection" }`. These commands omit `data.uid`: the terminal ignores it, so a lost answer is not sent again.

`Completed` sets the receipt to `Registered` and stores the device receipt, then posts a Journal Entry. `Failed` deletes the receipt. No answer leaves it `Unreconciled`. The cashier confirms that receipt from `list_shift_receipts` and `get_receipt`. A shift cannot close while one is still unreconciled. Registered movements change the expected cash at close.

`POS Service Receipt.status`: `Unreconciled`, `Registered`, `Rejected`. `movement_type`: `deposit`, `withdrawal`.

When the station app zeros the drawer on a Z-report, open and close also post a Journal Entry: opening cash in, expected cash out. That path needs the cash accounts on the POS Profile.

## POS Profile

Custom fields on **POS Profile**, installed from `fixtures/custom_field.json`:

| Field | Type | Purpose |
| --- | --- | --- |
| `pos_app` | Select `ERPNext` / `POSNext` | Required. POSNext only lists profiles set to `POSNext`. |
| `pos_station` | Link to POS Station | Terminal integration for this profile. Empty means stock POSNext behavior. |

**Mode of Payment** has `pos_method` (Select), from the same fixture. A fiscal sale reads it and sends that code to the agent. A mode used on a station sale must have this field set.

| `pos_method` | MCR code | Printed by MCR |
| --- | --- | --- |
| `cash` | `1` | NUMERAR |
| `card` | `2` | CARD |
| `voucher` | `3.1` | VAUCHER |
| `value_certificate` | `3.2` | CEC (CERTIFICAT VALORIC) |
| `ticket` | `3.3` | TICHET |
| `electronic_meal_ticket` | `5` | TME |
| `subscription` | `6` | ABONAMENT |
| `mia` | `7` | ALT TIP |
| `credit` | `8.1` | Credit |
| `leasing` | `8.2` | Leasing |
| `advance` | `8.3` | Avans |
| `earnest` | `8.4` | Arvuna |
| `pledge` | `8.5` | Gaj |
| `corporate_value_card` | `8.6` | Card valoric corporativ |
| `metrology_test` | `8.7` | Testare metrologică |
| `other` | `8.8` | Alt mod |

The server does not send these device codes. A sale sends `payments[].method` and `amount`. The MCR adapter maps `method` to the device number. Code `7` is only `mia`: the receipt prints «ALT TIP», and in POS this is an MIA payment. A code outside this list is not sent as `7`. Any value other than `payments[].method` from this list, including an old `type` of `Cash` or `Bank`, comes back as `UNKNOWN_PAYMENT`. That sale fails and the receipt is not registered. `get_receipt` maps the device code back to the same `method`.

## Documents

Module: **Moldova POS**. Child tables are marked with `*`. ERPNext documents this app only links to are in the right column of the diagram.

```mermaid
flowchart TB
  subgraph hardware [Hardware]
    Type[POS Device Type]
    Device[POS Device]
    App[POS Device App]
    Type --> Device
    Type --> App
  end

  subgraph station [Station]
    Station[POS Station]
    StationDevice["POS Station Device *"]
    Station --> StationDevice
    Device --> StationDevice
    App --> StationDevice
    User[User] --> Station
  end

  subgraph profile [Cashier profile]
    POSProfile[POS Profile]
    POSProfile -->|pos_station| Station
    POSProfile -->|pos_app| POSProfile
  end

  subgraph command [One terminal command]
    Call[POS Call]
    Station --> Call
    Call --> Receipt[POS Fiscal Receipt]
    Call --> Opening[Opening shift]
    Call --> Closing[Closing shift]
    Call --> Invoice[Sales Invoice]
    Call --> Service[POS Service Receipt]
  end

  subgraph receipt [Fiscal snapshot]
    Receipt --> Item["POS Fiscal Receipt Item *"]
    Receipt --> Payment["POS Fiscal Receipt Payment *"]
    Receipt --> Tax["POS Fiscal Receipt Tax *"]
    Receipt --> POSProfile
    Receipt --> Company[Company]
    Receipt --> SO[Sales Order]
    Receipt --> SI[Sales Invoice]
    Receipt --> Currency[Currency]
  end

  subgraph log [HTTP log]
    Log[POS Station Log]
    LogLink["POS Station Log Call Link *"]
    Station --> Log
    Log --> LogLink
    Call --> LogLink
  end

  subgraph shift [Stored fiscal shift]
    Shift[POS Shift]
    Device --> Shift
  end
```

| DocType | Depends on | Used by |
| --- | --- | --- |
| POS Device Type | — | POS Device, POS Device App |
| POS Device | POS Device Type | POS Station Device, POS Shift |
| POS Device App | POS Device Type. Role: `All-in-One`, `Fiscal Terminal`, `Payment Terminal`, `Printer` | POS Station Device |
| POS Station | User (`service_user`). Name `POS-ST-#####` | POS Profile, POS Call, POS Fiscal Receipt, POS Station Log |
| POS Station Device * | POS Station, POS Device, POS Device App | Device choice for a command |
| POS Call | POS Station. Optional: POS Fiscal Receipt, POS Service Receipt, opening shift, closing shift, invoice | Agent `pull_calls` / `push_result`, waiter, logs |
| POS Service Receipt | POS Station, POS Profile, Company, opening shift. Optional: POS Call, Journal Entry | Cash deposit and collection |
| POS Fiscal Receipt | POS Station, POS Profile, Company, Currency. Optional: POS Call, Sales Invoice, Sales Order | Sale payload, reconcile, PDF |
| POS Fiscal Receipt Item * | parent receipt | Match on `get_receipt` |
| POS Fiscal Receipt Payment * | parent receipt | Match on `get_receipt` |
| POS Fiscal Receipt Tax * | parent receipt | Tax snapshot |
| POS Station Log | POS Station | Desk diagnostics |
| POS Station Log Call Link * | POS Station Log, POS Call | Which calls were in one HTTP exchange |
| POS Shift | POS Device. Optional opening and closing references | Not used by the open/close flow yet |

`POS Call.command`: `open_shift`, `close_shift`, `sale`, `cash_deposit`, `cash_withdrawal`, `list_shifts`, `list_shift_receipts`, `get_receipt`.

`POS Call.status`: `Pending` → `Sent` → `Completed` or `Failed`. `Pending` means the station has not taken the call. `Sent` is set only by `pull_calls`. `Timeout` is set by the scheduler and is not sent to the station. `Canceled` means a `Pending` sale was dropped because the cashier repeated the same cart with a different payment. A `sale` still `Pending` or `Sent` after 5 minutes is published once more; its timer starts over.

A retry of the same unfinished cart keeps the same draft and the same fiscal receipt. Payments are not part of that identity. If the sale call is still `Pending` and the cashier chooses another tender, ERP cancels that call, rewrites the draft and the waiting receipt, then `submit_invoice` creates a new `sale` with the same `uid`. If the call is already `Sent`, a different tender is refused: the previous command is already on the station.

`POS Fiscal Receipt.status`: `Open`, `Registered`, `Invoiced`, `Unreconciled`, `Not Found`, `Rejected`.

Who writes which link:

| Event | Documents |
| --- | --- |
| Profile has `pos_station` | Override creates **POS Call** (`Pending`) on that station |
| `sale` | **POS Fiscal Receipt** is created first. `POS Call.pos_fiscal_receipt` and `POS Fiscal Receipt.pos_call` point at each other. `data.uid` is the receipt GUID |
| `push_result` success | Call becomes `Completed`. Post-handler fills the receipt from `receipt`. Then the original POSNext method runs |
| After POSNext returns | Opening shift, closing shift, or invoice is written back onto the call. Invoice is also written onto the receipt |
| Reconcile | New calls `list_shifts`, `list_shift_receipts`, `get_receipt` on the same station, all linked to the same receipt |
| Cash deposit or collection | **POS Service Receipt** plus a `cash_deposit` or `cash_withdrawal` call. A Journal Entry is written when the receipt becomes `Registered` |
| Every station HTTP call | **POS Station Log** plus one **POS Station Log Call Link** per call in the body |

Permissions on these DocTypes are System Manager only.

## Station API

Guest whitelisted methods. The station signs every request with HMAC-SHA256.

Headers:

| Header | Required on |
| --- | --- |
| `X-POS-Timestamp` | both |
| `X-POS-Nonce` | both |
| `X-POS-Signature` | both |
| `X-POS-Station` | `push_result` |

Signature:

```text
base64(HMAC_SHA256(shared_secret, "{pos_station}:{timestamp}:{nonce}"))
```

The timestamp must be within 60 seconds of the server time. A valid signature switches the request to the station's service user. That user is one per station and has no DocType permissions: the socket session must not read POS Call through the API.

| Method | Path |
| --- | --- |
| `socket_login` | `/api/method/erpnext_moldova_pos.api.pos_station.socket_login` |
| `pull_calls` | `/api/method/erpnext_moldova_pos.api.pos_station.pull_calls` |
| `push_result` | `/api/method/erpnext_moldova_pos.api.pos_station.push_result` |

`socket_login` takes `pos_station` and the same `X-POS-*` headers. It returns `sid` and `user`. The previous session of that service user is cleared. The sid lasts 10 minutes. The agent connects to Frappe Socket.IO with that sid and listens for `pos_call`. The event body is `{ "pos_call": "<name>" }`. It does not carry `command` or `payload`.

`pull_calls` takes `pos_station` and returns up to 10 open calls (`pos_call`, `command`, `payload`). `Sent` calls are included again until `push_result`. A `Pending` call is included only after this request marks it `Sent`. This is the only claim.

`push_result` takes `pos_call`, `success`, and `payload`. It completes a `Sent` call and runs the command post-handler. `payload` is stored on `POS Call.result`. A `Pending` call is rejected.

Payload sent to the station:

```json
{
  "device": {
    "serial_number": "..."
  },
  "user": "Cashier Name",
  "data": {
    "uid": "POS-CALL-NAME"
  }
}
```

`data.uid` is the POS Call name, except on `sale`, where it is the GUID stored on POS Fiscal Receipt (`uid`). The fiscal service keeps that value only when it is a GUID. `cash_deposit` and `cash_withdrawal` omit `uid`. Sale `data` also has `number`, `currency`, `amount`, `items`, and `payments`. Item fields are `code`, `name`, `qty`, `unit`, `price`, `discount`, `amount`, and `tax_rates` (ERPNext percents as stored, such as `20` for 20%). Payment fields are `method` and `amount`. `method` is Mode of Payment `pos_method` (`cash`, `card`, `mia`, and the other values in the table above). Only `cash` may be greater than the receipt `amount`; that difference is the change. The sum of every other method must be less than or equal to the receipt total. A sale that breaks this is rejected before a `POS Call` is sent to the station. The cashier quick amounts for a non-cash method stay at or below the amount still due. The Mode of Payment name is not sent. The terminal prints its own label from the device code the adapter chooses. Open-shift `data` has `uid` and `opening_balance`: the cash amount in lei. A positive amount is deposited on MCR; the reply then fills `receipt` from that service receipt (`receipt_number`, `amount`, `type` `deposit`, `cash_in_drawer`, `currency`, `text`) and keeps `receipt.uid` as this call's uid. A zero amount leaves the receipt empty and `receipt.cash_in_drawer` at `0`. `cash_in_drawer` is always present on `open_shift`. For `cash_deposit`, `cash_withdrawal`, and a service `get_receipt` it is the drawer after the operation, in lei, or `null` when the cash register omitted it. Close-shift `data` is `{ "uid": "..." }`. `cash_deposit` data is `{ "amount" }`. `cash_withdrawal` data is `{ "amount", "reason": "collection" }`. `list_shifts` data is `{}`. `list_shift_receipts` data is `{ "shift_id": "..." }`. `get_receipt` data is `{ "receipt_id": "..." }`.

The station replies with a normalized payload. Device field names stay in the station adapter.

```json
{
  "ok": true,
  "shift": { "shift_id": "10", "fiscal_id": "" },
  "receipt": {
    "uid": "POS-CALL-NAME",
    "id": "",
    "number": "",
    "mev_id": "",
    "amount": 0,
    "type": 0,
    "date": "",
    "verification_url": "https://..."
  },
  "receipts": [
    { "id": "", "number": "", "mev_id": "", "amount": 0, "type": 0, "date": "", "verification_url": "https://..." }
  ],
  "error": {
    "message": "",
    "code": "",
    "item_code": "",
    "tax_rate": 20,
    "device_vat": [{ "code": "A", "rate": 20 }]
  },
  "raw": {}
}
```

ERPNext reads `shift`, `shifts`, `receipt`, `receipts`, and `error`. `verification_url` is the only receipt-check link, and only an `http://` or `https://` value is stored. `error` is set when the command fails. `raw` is stored for diagnostics and is not interpreted.

`raw` is one object when the command made a single terminal call: the body the adapter assembled. Two or more calls replace `raw` with an array of the original terminal bodies, in call order. Each element is the body as the terminal returned it, without fields the station added. A call that did not answer (timeout, disconnect, terminal off) is left out. The station copies each body when it arrives, so later processing does not change it. A device poll from the monitor is not one of these calls. The same rule applies to MCR and SmartOne: the station counts every terminal request and substitutes the array before `push_result`. A cash deposit or withdrawal is not read from `raw.response.serviceReceipt`. Those fields are on `receipt` (`receipt_id`, `receipt_number`, `uid`, `amount`, `type`, `cash_in_drawer`, `currency`, `text`).

An unreconciled POS Fiscal Receipt is resolved in ERPNext, not in the station:

1. `list_shifts` with empty `data`. The station returns every shift it can read. ERPNext keeps the one shift whose `opened_at` / `closed_at` contains `sale_at`. An empty `closed_at` means the shift is still open and ends at the current time.
2. `list_shift_receipts` with `data.shift_id`. ERPNext picks one row with a numeric `amount`, sale `type` `0`, then `number`, `mev_id`, `id`, and the closest `date`. A null amount or a null type does not match.
3. `get_receipt` with `data.receipt_id`. ERPNext accepts it only when `amount`, `items` (`code`, `qty`, `price`, `amount`), and `payments` (`method`, `amount`) match the POS Fiscal Receipt. `method` must be one of the values in the table above.

`list_shifts` success payload:

```json
{
  "ok": true,
  "shifts": [
    { "shift_id": "10", "fiscal_id": "", "opened_at": "", "closed_at": "" }
  ],
  "raw": {}
}
```

`list_shift_receipts` data is `{ "shift_id": "10" }`. The success payload uses `receipts` as in the sale reply. `closed_at` is an empty string while the shift is open.

`get_receipt` data:

```json
{ "receipt_id": "device-receipt-id" }
```

`get_receipt` success payload:

```json
{
  "ok": true,
  "receipt": {
    "id": "device-receipt-id",
    "number": "",
    "mev_id": "",
    "amount": 0,
    "type": 0,
    "date": "",
    "verification_url": "https://...",
    "items": [
      { "code": "", "name": "", "qty": 1, "unit": "", "price": 0, "amount": 0 }
    ],
    "payments": [
      { "method": "cash", "amount": 0 }
    ]
  },
  "raw": {}
}
```

Amounts are currency units and quantities are counts, the same units as a `sale` command. `items` and `payments` are the device lines after the adapter maps them back to `method`. An unknown `receipt_id` is a failed result with `error.message`, not an empty receipt. A payment outside the method list is `UNKNOWN_PAYMENT` on a failed sale, and that receipt is not registered.

## Scheduler

Every 2 minutes:

`erpnext_moldova_pos.services.pos_call_timeout_watcher.mark_timed_out_pos_calls`

Calls in `Pending` or `Sent` older than 5 minutes become `Timeout`, except `sale`. A sale with no station result keeps its status, is published once more, and is pulled again with the same `data.uid`. Silence is not a rejection.

## Installation

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch develop
bench install-app erpnext_moldova_pos
```

Install ERPNext and POSNext on the same bench first. After install, `bench migrate` loads the POS Profile custom fields from fixtures.

## Development

Local site used for this app: `development.localhost`.

```bash
cd apps/erpnext_moldova_pos
pre-commit install
```

Pre-commit runs ruff, eslint, prettier, and pyupgrade.

Python line length is 110, indent is tabs (`pyproject.toml`).

## License

MIT
