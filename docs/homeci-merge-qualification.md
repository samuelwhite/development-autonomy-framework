# HomeCI receipt qualification for the disposable merge gate

The qualification profile is `disposable-homeci-qualification`. The gate
limits it to repository `disposable-documentation`, literal ref
`refs/heads/main` and `docs/merge-gate.md`. A proposal must modify only
that regular Markdown file, be a direct child of current main and propose
the candidate commit itself for publication. These checks run again in the
receive hook at the protected ref update.

## Policy and custody

Start with the existing merge-gate policy fields. Set the exact approved
runner, trusted test SHA-256, independent approver raw-key SHA-256 and
collector public PEM SHA-256. Add `homeci_workflow` as the assigned workflow
identifier, `workflow_revision` as its exact Git revision and
`observation_key_sha256` as the control-plane observer's public PEM
SHA-256. Compute the canonical policy digest with DAF. Pin the public keys
from the independently verified owner configuration before issuing the
approval. All three Ed25519 identities must differ. The local rehearsal
uses transient test keys. A real non-production policy requires the
approved route's actual keys and workflow revision.

Run the collector under its own unprivileged Linux account. Its key
directory and private receipt-store parent are mode 0700. The private key
is a single-link regular file, owned by the collector and mode 0600.
Install the reviewed policy, trusted test and Git mirror outside the
candidate checkout. Keep those inputs beyond runner and publisher write
access. Export only the public key and three signed receipt files to the
operator.

## Independent run readback

The trusted control-plane exporter must read the single approved
reservation and authoritative HomeCI run, original attempt and producing
job state before issuing a readback. Corroborate the exact workflow
revision, runner, observed checkout commit and document blob, reviewed
test and completion status. Refuse ambiguous or duplicate runs, later
attempts, failed checks and mismatched observations. Protect the
observer's signing key from the runner, collector and publisher. This
adapter needs the selected HomeCI route's authenticated readback. The
offline harness supplies a synthetic signed readback for rehearsal.

The envelope has `statement`, `signature` (base64) and
`public_key_pem`. The Ed25519 message is the byte string
`daf-homeci-merge-observation-v1\0` followed by canonical UTF-8 JSON.
The statement fields are defined by
`scripts/homeci_merge_evidence.py`. The signed scope binds the repository,
target ref, approved base, candidate ref and commit, proposed commit,
policy and test digests and both document blob digests. The readback also
binds the exact approval digest, workflow revision, runner, checkout
commit and blob, run ID, attempt, job ID, passing result and completion
time. The HomeCI run must pass the reviewed test on the approved commit.

The collector verifies the signed approval and independent readback,
reconstructs the merge scope from its own Git mirror and runs the
hash-pinned test on the exact document blob outside the candidate
checkout. It calls the signing operation after those checks and a final
scope and policy readback. The signed receipt uses the same
`producer.json`, `producer.sig` and `checkout.zip` format as the Victoria
collector. The new signature domain is `daf-homeci-merge-producer-v1\0`.
DAF checks the observation independently and compares the producer
statement with its exact run, attempt and job. The stored gate decision
includes those identifiers and the observation and archive digests.

## Local reproduction

From the reviewed worktree on the offline disposable Linux guest, with
Git, OpenSSL 3, Python 3.12+, and `setpriv`:

~~~sh
sudo python3 -B scripts/qualify_repository_merge_gate_linux.py \
  --disposable-linux --homeci-rehearsal --evidence /tmp/homeci-merge-rehearsal.json
~~~

The rehearsal runs the collector CLI as a separate Linux principal and
checks that the runner, publisher, developer and Git service cannot read
its key. It signs synthetic cases for the wrong run, attempt, producing
job, candidate and approval, and refuses the old fixture signature
domain. It records the approved scope, signed test readback, signed
receipt, admission decision and before/after refs.

## Non-production access decision

Forge's existing `homeci-smoke` only tests the Forge checkout and retains
an unsigned artifact. The #207 collector uses Victoria-specific
authorization and evidence. The documented M2 lab uses offline fixtures.
The proposed pilot needs a named non-production runner and workflow
revision authorised for one test of this disposable repository, a
read-only authenticated exporter of its reserved original run and job,
and a separate collector identity with a private signing key and
receipt store. Pin the observer and collector public keys and seal the
exact proposal before requesting the one run. Verify the resulting real
receipt and compare its checkout commit to the post-publish protected ref.
