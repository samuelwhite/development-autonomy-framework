# Reusable HomeCI relay for disposable documentation

The relay accepts independently sealed changes to `docs/merge-gate.md` on
`refs/heads/main` in `disposable-documentation`. It runs
`scripts/check_merge_gate_document.py` from the installed definition on
`home-ci-01`. The operator, independent collector and HTTPS receive hook
continue to verify the approval, evidence and proposed fast-forward as
described in [the operator runbook](repository-merge-operator.md).

## One-time host setup

Have the HomeCI owner review installation of these two standing routes.
The previous task's routes are bound to its old command and store. Leave their
keys, sudo rules, evidence and readback intact.

1. Install the reviewed scripts and their `src/daf` dependencies in the
   root-owned `/opt/homeci/daf-disposable-docs-relay` directory. Give the
   isolated checkout unit read access to the source files and no write access.
   Build `definition.json` as a canonical native definition manifest with
   workflow `daf-disposable-docs-v1` and SHA-256 of each deployed source,
   including the relay, native launcher, verifier imports and trusted test.
   Compute the revision with `homeci_disposable_job.definition_revision`.
2. Install the active `policy.json` beside that manifest. Pin the new
   definition revision and trusted test hash, and use the existing independent
   approver, observer and collector fingerprints. Install only the existing
   observer and collector public PEMs there as `observer.pem` and
   `collector.pem`. Keep the observer's existing root-only key and the
   independent collector's key in their existing custody. Install the same
   policy on the disposable Git service and independent collector.
3. Create `/var/lib/homeci/daf-disposable-docs-relay` owned by root with mode
   `0700`. Keep it private and retain consumed approval slots for the
   lifetime of the pinned policy. Drain HomeCI using its existing capacity
   lock for installation. Preserve the existing lock's ownership and mode.
4. Add the two dedicated forced SSH command bindings below behind the
   existing relay and pinned host key. Reuse the existing dispatch and
   readback account separation with distinct scoped keys. Set `restrict`
   on both authorised key entries. Give each account passwordless sudo for
   only its exact fixed invocation, including all literal arguments.
   Use root-owned wrappers if needed to fit local sudoers conventions.
   Do not forward `SSH_ORIGINAL_COMMAND`, any caller path or any caller
   environment into those wrappers. Validate sudoers and the live bindings
   before using a seal.

~~~text
/usr/bin/python3 -I -B /opt/homeci/daf-disposable-docs-relay/scripts/homeci_disposable_relay.py dispatch --state /opt/homeci/daf-disposable-docs-relay --store /var/lib/homeci/daf-disposable-docs-relay --observer-key /var/lib/homeci/daf-disposable-docs-v1/signer/observer.key
/usr/bin/python3 -I -B /opt/homeci/daf-disposable-docs-relay/scripts/homeci_disposable_relay.py readback --state /opt/homeci/daf-disposable-docs-relay --store /var/lib/homeci/daf-disposable-docs-relay --observer-key /var/lib/homeci/daf-disposable-docs-v1/signer/observer.key
~~~

Verify that neither account can open a general shell, use forwarding, alter
the installation or read keys and task records directly. Use the dispatch
binding for validation and launch. Use the readback binding for export,
diagnostics and recovery of a completed original result.

## Each task

1. Read the disposable Git service's current `main`. Prepare one commit
   directly on it and a Git bundle with those exact `main` and feature refs.
   Build the existing #54 packet with the installed policy, definition
   revision and bundle digest. Obtain a current independent approval for
   the exact scope. Start a new private directory and journal for the seal.
2. Put the #54 operator inputs in that directory. In the same private
   directory, create a new random 32-byte hex read key once. Keep it for
   restart and send it only over the pinned SSH connection.

~~~sh
umask 077
python3 -c 'from pathlib import Path; import secrets; Path("relay-read-key").open("x").write(secrets.token_hex(32) + "\n")'
~~~

3. Use the existing HTTPS, publisher, collector and admission settings for
   `routes.json`. Set `readback_missing_path` to
   `/homeci-disposable-relay/original.json`. Set the following commands as
   argv arrays, with the executable and paths absolute. For each row the
   common options are `--private TASK_DIR --packet-sha256 PACKET_SHA256
   --ssh-config SSH_CONFIG --host ALIAS`.

| Operator command | Client action | Host alias |
| --- | --- | --- |
| `dispatch` | `run` | Dispatch |
| `readback` | `read-original` | Readback |
| `recover_export` | `recover-original` | Readback |

   Each argv starts with `/usr/bin/python3 -I -B`, the absolute path to
   `homeci_disposable_relay_client.py` in the reviewed DAF checkout, and
   the action. The same private SSH config and forced bindings serve all
   tasks. The host chooses the slot from the canonical approval digest.
   Readback also requires the matching task read key.

   For an operator VM with no network adapter, keep the existing one-packet
   serial bridge. Have its host-side route supervisor invoke the same client
   with the matching private packet and pinned SSH configuration. Carry
   only the existing exact packet ID and fixed operation across the serial
   interface. The bridge can reuse its per-journal dispatch intent.

4. Run the client with action `validate` on the dispatch alias and all the
   common options. Require `validated` with the exact approval digest.
   Validation writes no task slot and can be repeated after a busy capacity
   lock. Then run the existing operator from the reviewed checkout.

~~~sh
python3 -B scripts/live_repository_merge.py run \
  --private "$TASK_DIR" --packet-sha256 "$PACKET_SHA256"
~~~

The operator records dispatch intent before transmission. HomeCI verifies
the seal and checkout, then atomically claims the seal's slot before taking
the capacity lock and creating the native attempt. Git bundle parsing and
the pinned test run in restricted units. A launch that loses the capacity
race consumes the seal and retains exit 75 without running the test. Read
that diagnostic using action `read-diagnostic` on the readback alias.

After a lost reply, use the same command, task directory and journal. The
readback binding can export a completed native result from the original
reservation if the export write was interrupted. If no passing native result
was retained, the operator cannot produce a receipt. Keep the slot for
investigation. The independent collector still checks the original
observation and its own exact Git checkout before signing.

## Rehearsal and live evidence

~~~sh
python -m pytest -q tests/test_homeci_disposable_relay.py
~~~

The rehearsal uses synthetic authorities and a local native runner adapter.
It submits two separate sealed changes against one policy and store, invokes
the real trusted test and signed receipt path, and advances one protected
local Git repository through HTTPS. It also covers cross-task readback,
invalid approval, scope mismatch, a replay, a capacity refusal, and a dropped
reply before the native export became available.

For live qualification, record the post-sign-out validation, one native
run/attempt/job tuple, the observer export, signed receipt and resulting
protected `main`. Compare the same commit across all three sources. Use the
existing disposal and evidence custody procedure for the disposable
environment.
