# Victoria documentation pilot operator

The Victoria operator runs from a reviewed DAF checkout with Python 3.12+,
OpenSSL 3 and an authenticated GitHub CLI. Its inputs and outputs belong in the
consumer's private workspace. Copy the collector's receipt into a local
read-only directory that contains `producer.json`, `producer.sig` and
`checkout.zip`.

Use the same three-field sealed approval envelope as the Python pilot
(`schema_version`, `binding_sha256` and absolute `journal` directory). The
Victoria binding has these fields.

- `scope` is the exact #207 scope, including the candidate PR/base/head,
  permitted Markdown path, document blob digests, validator workflow and
  revision, trusted source digests, runner and producer job.
- `signed_approval` is the independently issued Ed25519 envelope from the
  Victoria validator protocol. `task_sha256` is the canonical SHA-256 of its
  signed statement and the key of the dedicated journal reservation.
- `approver_key_sha256` and `producer_key_sha256` pin the independent
  approver's raw key and the collector's exact public PEM. Obtain both
  fingerprints through the operator's trusted configuration. The command
  compares them with the sealed binding.
- `required_check_workflow_id` identifies the approved workflow that provides
  `contract-acceptance` from GitHub Actions app 15368 on the exact draft.

Example with private local inputs and placeholder configuration.

~~~text
python scripts/live_victoria_pilot.py binding.json approval.json receipt collector-public.pem --approval-sha256 <sealed-approval-digest> --repository <owner/repository> --approver-key-sha256 <approver-pin> --producer-key-sha256 <collector-pin>
~~~

Use `--dispatch` only under the separate authority for one dispatch. With
that option the operator verifies the signed scope and live protected PR
checks, commits a reservation, rechecks the gates and sends at most one
request. After an unanswered dispatch, invoke the operator with the same
approval and journal. It recovers the original attempt by reading GitHub.
An existing reservation prevents a second request even with `--dispatch`.
The operator returns `pending` while GitHub evidence is incomplete.

An accepted verdict requires GitHub to corroborate the exact original run
and producer job, and the independently pinned collector signature to cover
that identity and archive. GitHub runs for another candidate, reruns,
duplicate dispatches, missing receipts and changed bytes block acceptance.
An accepted verdict leaves the candidate at draft review.
