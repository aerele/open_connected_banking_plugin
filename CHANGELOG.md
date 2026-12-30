# Changelog

All notable changes to this app. Each entry names the pull request.

## Unreleased: #11

### Fixed
- Webhooks from Open were ignored: the sandbox sends the type in `event_category` ("fund_transfer") and the step in `event` ("fund_transfer_batch_request_initiated"), not `"event": "fund_transfer"` as in the docs. The receiver now reads `event_category`, then `event` (#10).

## 2026-12-30: #9

### Added
- Open's `fund_transfer` and `statement` webhooks. A signed webhook queues the status check of its payout or statement request at once; polling stays as the fallback. New fields in Open Settings: Webhook URL and Webhook Signing Secret.

## 2026-12-29: #8

### Changed
- Settled payouts are checked for returned payments each hour for the first day after the OTP, then once a day until day 7: about 30 calls to Open per payout instead of 168.

## 2026-12-28: #6

### Fixed
- Small problems from the code review (#2, section 4, listed again in #7): permission checks on Draft save, statement matching and the supplier advance; escaped Open's text in the payout form; the OTP is hidden and limited to 3 refusals; RTGS and IMPS amount limits, checked on save and set in Open Settings; the Payment Entry is dated when the OTP was submitted, or today if ERPNext refuses that date; a payout that reached the bank cannot be deleted; the reconciliation report needs a date range of at most a year; indexes on payout and statement status and the bank reference; one Open Bank Account per ERPNext Bank Account in the database.
- A statement fetch or status check stopped by a deadlock, or by a refused read under snapshot isolation, now saves the result as Failed and tells the user.

### Changed
- CI has a third job, develop with HRMS, so the Expense Claim tests run.

## 2026-12-28: #5

### Fixed
- The eleven medium problems from the code review (#4): expired job tokens, HTTP 4xx handling, one status job per payout, returned payments, the payout call log, bill groups, protected fields, the ERPNext Bank Account link, statement fetches in the background, and duplicate statement imports.

## 2026-12-26: #3

### Fixed
- The six high problems from the code review (#2): two payouts for one invoice, Journal Entry limits, changed beneficiary accounts, a wrong OTP blocking a payout, cancelled Payment Entries, and invoice hold and currency checks.

## 2026-12-22: #1

### Fixed
- CI uses the MariaDB 11.8 service image, so the tests can start.
