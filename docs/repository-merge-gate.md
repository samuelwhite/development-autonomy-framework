# Disposable repository-independent merge gate

Run from the DAF checkout with Python 3.12 or later, Git and OpenSSL 3.

~~~powershell
python -B scripts/rehearse_repository_merge_gate.py --evidence .merge-gate-evidence.json
python -m pytest tests/test_repository_merge_gate.py
~~~

The first command creates a disposable bare Git server, client repository and
temporary credentials. It prints and optionally saves the exact resulting
commits and refusals. The repositories and private fixture keys are removed
when the rehearsal exits. The only file changed by any candidate is
`docs/merge-gate.md` in the disposable repository.

## Admission

DAF reads the protected base and proposed candidate ref from the bare
repository. Its approval binds the configured repository identity, literal
`refs/heads/main`, current base, candidate ref and commit, proposed main
commit, document blob digests and active policy digest. The policy pins the
trusted test bytes, approver key, separate producer key and runner. This
prototype admits one direct child of the base with exactly one modification
to a regular Markdown file. The proposed main commit must equal the tested
candidate commit.

The **offline HomeCI fixture** runs an independently pinned document test on
the exact Git blob, outside the candidate checkout. The baseline fails the
test because the verification section is missing. A passing candidate
produces the existing `producer.json`, `producer.sig` and `checkout.zip`
wire format. The merge-specific signed identity includes the approval digest,
exact scope, fixture run and job, original attempt, result and completion
time. The fixture keys and synthetic run IDs are for this disposable test.

The gate reuses DAF's canonical digest, Ed25519 verification and signed
receipt reader. The merge approval uses its own signature domain and
purpose. The dispatch journal tracks a different event and is unnecessary
here. A successful DAF decision is stored atomically in server-owned state
before the publisher can push. There is no network endpoint for creating
decisions. A refusal includes a reason and a concrete next action.

## Git enforcement

Clients push through Git smart HTTPS to a loopback server. Git verifies
the temporary server certificate. The server derives the role from the
authenticated credential and installs the role in the receive-pack process
environment. A claim in a request header or a publisher username paired
with the developer credential cannot supply that role.

The receive hook allows feature-branch updates. A main update requires the
publisher role, a current DAF decision for the exact new commit and another
read of the active policy, feature head and approved old main. The server
serializes writes, and Git commits the ref update against its expected old
value. The rehearsal submits two verified updates on the same base. Exactly
one wins, and the other must be reverified against current main. A forced
client push still goes through the hook. Main deletion is refused.

## Boundary and live prerequisites

The portable rehearsal runs the server and clients under one workstation
account. For the separate Linux identity proof, copy this worktree into an
offline disposable Linux guest with Git, OpenSSL 3, Python 3.12 or newer and
`setpriv`. From the guest run:

~~~sh
sudo python3 -B scripts/qualify_repository_merge_gate_linux.py \
  --disposable-linux --evidence /tmp/daf-merge-gate-linux.json
~~~

The launcher uses three distinct unused numeric UIDs and GIDs with no
supplementary groups. The Git service owns the bare repository and hook.
The launcher owns the active policy and its trust pins. Both clients
attempt to open protected files for write, create entries in protected
directories, and replace the hook and policy. The HTTPS exercise then
runs with Git itself under the corresponding client identity. The
publisher has a separate local Git directory and reads candidate objects
from the developer's fixture checkout. The trusted fixture launcher
retains decisions through a private channel to the service. Git clients
have no access to that channel.

The proof uses synthetic approval and producer keys and the fixture-only
policy. A non-production pilot requires an independently approved
HomeCI test path that signs the exact merge scope and approval digest,
the approved producer's pinned key, and a reviewed DAF policy profile
that accepts that evidence. Retain the actual signed receipt and compare
its candidate commit with the resulting protected ref before relying on
the integration.

Victoria #207 and its existing live admission rules are outside this demo.
