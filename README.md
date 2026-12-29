### Open Connected Banking

Open Connected Banking ([open.money](https://open.money)) for ERPNext. It syncs bank accounts and balances, imports bank statements into Bank Transaction, pays suppliers and employees from ERPNext over NEFT, RTGS or IMPS with an OTP approval, and reconciles those payments.

The desk matches Open's own ERPNext app: the **Open Banking** sidebar with Payouts, Bank Accounts, Statement Requests, Payout Reconciliation, and Setup (Open Settings, API Audit Log).

### Installation

Requires ERPNext. HRMS is optional; you need it only to pay Expense Claims.

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch develop
bench --site <site> install-app open_connected_banking_plugin
```

Install and every `bench migrate` add an index on Bank Transaction (bank account, transaction id), which statement imports need.

### Setting up Open

1. In the Open dashboard (app.open.money → Developer → API Keys), generate an access key and secret key.
2. Ask your Open account manager to whitelist your server's public IP. Live keys only work from whitelisted IPs.
3. In ERPNext, open **Open Settings** and enter the base URL (`https://banking-api.open.money`), the sub-merchant ID and both keys. Click **Test Connection**. Optionally set the **Default Transaction Type** for new payouts.
4. Open **Open Bank Account** and click **Sync Accounts**. Link each account to an ERPNext **Bank Account** that is a company account with a GL account.

### Roles

| Role | Can |
|---|---|
| Open Payout Maker | Create payouts and send them to the bank. |
| Open Payout Approver | Enter the OTP that approves a payout. Create Payment Entries for paid lines. |
| Open Payout Viewer | Read payouts and the reconciliation report. |

Makers and approvers can both cancel a payout while it is a Draft or Awaiting OTP; after submission it cannot be cancelled. The user who initiated a payout cannot approve it, even if they hold both roles. System Manager does not get these roles automatically.

The Payment Entry for a paid line is posted as the approver, and ERPNext checks that they can read the document it pays. So makers and approvers also need read access to the source documents: Accounts User covers Purchase Invoices and Journal Entries, and Expense Claims need an HRMS role such as HR User. Without it, initiating or approving the payout stops before anything is sent to the bank.

### How a payout works

1. **Draft:** the maker adds Purchase Invoices, Expense Claims, Journal Entries or a group of bills, with the payee's ERPNext Bank Account. Only the masked account number is stored on the payout. Saving a Draft needs read access to each document on it. RTGS lines must be ₹2,00,000 or more and IMPS lines ₹5,00,000 or less, as the bank requires; the Draft save and Initiate both check this, and Open Settings can change the two limits.
2. **Initiate with Open:** the app locks the documents, checks again that each one can be paid (submitted, not on hold, same company and currency), and checks that no other live payout already covers the same amount. A Journal Entry line is limited to what the entry still owes. The app reads each payee's Bank Account again, shows that account on the payout, and remembers it. The batch is sent to the bank in a background job; if a payee's account changed in the meantime, nothing is sent and the payout goes back to Draft. The status becomes **Awaiting OTP**.
3. **Enter OTP & Submit:** an approver enters the OTP. It is held in the cache for 10 minutes and never stored in the database. When the bank answers, the **Transfer Result** dialog shows each line's result and UTR.
4. Paid lines get a submitted Payment Entry, with the bank's UTR as the reference number. It is dated the day the OTP was submitted, which is when the bank paid, even if it is created later. If ERPNext refuses that date (a closed accounting period, a frozen date), it is dated today and its remarks give the transfer date. Payouts still in progress are polled every 5 minutes. A payout whose status has not changed for 3 days goes to **Needs Review**, so an approver sees it; it is still polled for 3 more days, and **Refresh Status** always works.

If the bank turns down the OTP on every line (`invalid_otp`, `token_expired`), the payout goes back to **Awaiting OTP**: enter the OTP again or cancel the payout. After 3 refused OTPs the payout cannot be approved; cancel it and initiate a new one.

Only a payout that was never sent to the bank can be deleted. A payout cancelled after Initiate stays as the record of its batch.

If the bank returns a payment after reporting it paid, the payout goes to **Needs Review** and the line says which Payment Entry still records it. Cancel that Payment Entry once the money is back; the document can then be paid again.

If a paid line's Payment Entry is cancelled, the line keeps holding its document, so no other payout can pay it again. Amend the cancelled Payment Entry with the same party and amount (an amendment that differs is not linked), or use **Create Payment Entries** on the payout.

If the bank's answer is unclear (timeout, unknown status, a line missing from the response), the payout goes to **Needs Review**. It is never re-sent with a new batch ID, because the first request may have gone through. Check it with **Refresh Status**. If it cannot settle, an approver who did not initiate it can **Close Payout** with a reason, once the bank confirms which lines were not paid. Those lines release their documents; Paid lines keep theirs. A payout that the bank is still processing, or a line with a bank reference (UTR) that is not Paid, cannot be closed.

Statuses: Draft, Initiating, Awaiting OTP, Submitting, Submitted, Completed, Partially Completed, Failed, Needs Review, Cancelled, Closed.

### Statements and matching

**Fetch Statement** imports bank lines as submitted Bank Transactions. It runs in the background and shows the result when it is done; a part that fails is saved as a Failed request with the reason. Ranges longer than 29 days are split into parts. Lines already imported are skipped, so overlapping ranges are safe. Some banks (HDFC on Open) answer asynchronously; those requests stay Pending and are checked every 10 minutes for up to 24 hours.

On a completed Open Statement Request, **Match by UTR** reconciles lines with Payment Entries that carry the same reference number and amount. It needs write access to Bank Transaction and read access to Payment Entry, as the Bank Reconciliation Tool does. Anything else can be matched in the Bank Reconciliation Tool.

The **Open Payout Reconciliation** report needs a date range of at most one year.

### Scheduled jobs

| Every | Job |
|---|---|
| 5 minutes | Poll in-flight payouts, one background job per payout |
| 10 minutes | Poll pending statement requests |
| Hour | Refresh balances; check settled payouts for payments the bank returned: each hour in the first day after the OTP, then once a day until day 7 |
| Day | Sync accounts, delete old API logs |

Scheduled sync runs only when **Enable Scheduled Sync** is checked in Open Settings. API logs older than **API Log Retention (days)** in Open Settings are deleted daily (0 keeps them). Logs of the calls that move money (initiate and submit) are written straight to the database, in the same transaction as the payout's new state, and the daily purge never deletes them. If the background job fails after the bank call, that log row is rolled back with the rest of the job; the payout keeps its batch id, saved before the call, so Refresh Status still finds the batch at Open.

### Webhooks

Open can tell the app at once when payouts finish (`fund_transfer`) and when an HDFC statement is ready (`statement`), instead of waiting for the next poll. To turn them on:

1. Copy the **Webhook URL** from Open Settings (Webhooks section). Open must reach it over HTTPS from the internet.
2. In Open's dashboard, under **Webhook Configuration**, enter that URL.
3. Copy the signing secret Open shows next to the URL into **Webhook Signing Secret** in Open Settings. It is not the Secret Key.

A webhook is accepted only if its `X-Webhook-Signature` is the HMAC-SHA256 of the body with that secret, and, when it carries Basic credentials, they are the Access Key and Secret Key in Open Settings. The app does not act on the statuses in the body: it queues the same status check as the scheduler, which reads the batch or the statement from Open's API. A `fund_transfer` for a Completed payout is checked too, so a returned payment shows up at once.

Without a signing secret, every webhook is refused and the app keeps polling. Polling stays on with webhooks too, so a webhook that never arrives changes nothing. Each accepted webhook is written to Open API Log as `WEBHOOK`, with the body only when **Log Request Bodies** is checked. A refused one (wrong signature or Basic credentials) is logged at most once a minute for each reason, because anyone can post to the URL; without a signing secret nothing is logged.

A webhook that arrives while a status check of the same payout is already running adds no second check: two checks at the same time could save Open's older answer over the newer one. Until day 7 after the OTP the next scheduled check reads the change. After day 7 there are no scheduled checks, so a payment returned then is seen only through **Refresh Status** or a later webhook.

Frappe reads a Basic `Authorization` header as its own API-key login and refuses Open's. On the webhook URL only, a `before_request` hook checks that header and removes it before Frappe's check.

### Sandbox

Open's sandbox uses the same base URL. Sandbox keys start with `sb_`, and responses are mocked, so no money moves. A site only accepts sandbox keys when its site config enables it:

```bash
bench --site <site> set-config open_sandbox_enabled 1
```

On such a site, Open Settings shows **Environment**; set it to Sandbox for `sb_` keys.

With sandbox enabled you can:

- link a sandbox account from the Open Bank Account list (**Link Sandbox Account**);
- set **Sandbox Test Result** on a payout line: `SUCC_`, `FAIL_` or `PEND_` sets the outcome;
- use OTPs `000001` to `000009` to get failed, pending, initiated, pending from bank, OTP initiated, sent to beneficiary, returned, invalid OTP and token expired.

### Not in this version

Open's `beneficiary_addition` webhook is not handled: the app does not add beneficiaries at Open.

### Development

```bash
cd apps/open_connected_banking_plugin
pre-commit install
bench --site <site> set-config allow_tests true
bench --site <site> run-tests --app open_connected_banking_plugin
```

Tests use an in-memory fake of the Open API and make no network calls.

### License

MIT. Based on Open Financial Technologies' [open-connected-banking-erp-next-plugin](https://github.com/bankopen/open-connected-banking-erp-next-plugin), also MIT. See `NOTICE`.
