# Native HomeCI run for disposable documentation

The dedicated job is `daf-disposable-docs-v1` on `home-ci-01`. It
uses HomeCI's native Linux service result. Forge does not dispatch this
job and the DAF receive hook does not query GitHub.

The definition revision is the Git blob ID of canonical `definition.json`.
The manifest pins every Python source supplied to the guest, including
the existing trusted documentation test. The packet also records SHA-256
digests for the definition and candidate bundle. Pin the job under
`/opt/homeci/daf-disposable-docs-v1` using root-owned paths. Verify
the archive sources and manifests before invoking any package code.

## One run and an authenticated readback

A guest administrator checks the guest identity and the effective
systemd capabilities, then checks the existing HomeCI capacity lock
at /run/homeci-capacity/job.lock. Confirm it is a regular root-owned
0660 file in group homeci-capacity. Use the packet's nonblocking lock
command when the guest is idle. Exit 75 leaves the run unreserved.
The
launcher verifies the signed approval and two public key pins before
writing a one-use reservation. It imports the exact Git refs into a
private bare repository and feeds only the document blob to the pinned
Python test. The systemd job uses a dynamic unprivileged user, private
network and temporary directory, a read-only system filesystem, hidden
home directories and bounded time and resources. The launcher records
the native exit and assigned run, original attempt and job identifiers
in a root-owned private store. The job account has no signing key.

The root-side observer signs an exact observation only after successful
execution. Export `original.json` via the single-purpose
`homeci-daf-export` SSH account and packet's forced-command key.
Install only that key for this account and allow key authentication
through the existing pinned jump. The fixed command can return only
the completed public record. A repeat launch is refused by the
reservation. If the launch response is lost, read the same exported
record. If the signed export was interrupted after the private result
landed, the packet's `recover-export` command recovers it from
the original result without starting the test.

## Validation and durable diagnostics

The native `validate` action acquires the existing capacity lock and
uses the same staged policy, definition, checkout, approval and signer
pins as launch. It stops before the native reservation, test and export.
Use the action through a fixed guest launcher, with the same sudo
identity as the dispatch command. The diagnostic records the effective
UID, invoking account, exit status and sanitised refusal before writing
the SSH reply. Read it through the scoped readback after an interrupted
response. A separate diagnostics directory lets the validator inspect a
stopped slot without appending files to its audit trail.

For a new provisioned task, invoke `run --use-capacity-lock --record-diagnostics`
with the normal pinned inputs. This retains the native launch result
even if the SSH reply is lost. The lock is opened without creating a file
and verified against its expected owner, group and mode. Busy capacity
returns exit 75 and `homeci_capacity_busy` before any reservation.

## Use the existing gate

Verify the signed observation and its checkout/ref binding against the
sealed approval and policy. Give the `observation` member to
`collect_homeci_merge_receipt.py`. Run it under the isolated
collector account using the same immutable Git bundle imported into
its own bare mirror. Keep the collector's key and retained receipt
directory outside the runner and publisher. The collector independently
reruns the pinned test on the same document bytes before signing. This
is a collector-side check and consumes no additional HomeCI run.

Supply the observed run, signed approval, signed receipt and pinned
collector public key to the existing `GitServer.admit` operation.
The publisher then sends the approved candidate to `refs/heads/main`
over the authenticated Linux HTTPS transport. Save the before/after
refs, DAF decision, signed observation and receipt. The observed
checkout, receipt commit, admitted commit and resulting ref must be
identical.

## Provisioning decision

The staged public keys come from a dedicated offline vault on the
retained scratch VDI. Their private counterparts are separately owned
and mode 0600. The proposed guest installation needs only the
observer private key in the root-owned signer directory. Retain the
approver and collector private keys under their separate principals.
Install the export client identity only for readback. The approving
operator issues a fresh signed approval for the packet's exact
`approval-scope.json` after authenticating and checking the guest.
Keep the reservation and original evidence with this qualification;
recover through the existing slot.
