# Disposable repository merge operator

Run from a reviewed DAF checkout on Linux once the task is independently
sealed and the fixed routes for that exact task are provisioned.

~~~sh
python3 -B scripts/live_repository_merge.py run \
  --private /srv/daf/private/merge-task \
  --packet-sha256 "$REVIEWED_PACKET_SHA256"
~~~

Use the same command and private directory after a restart. Exit 0 means
the exact candidate is observable on protected main using the retained
proof. Exit 2 means the reserved native result or publication has yet to
be observed. Exit 1 emits a refusal. The operator reserves one dispatch
in SQLite before sending, verifies the independently signed original
attempt, verifies the signed checkout archive, then asks the Git server
to record a decision. The publisher sends the exact commit over HTTPS
under a lease for the approved old main. The hook also checks the
decision, live main, active policy and candidate ref.

The [reusable HomeCI relay runbook](homeci-reusable-disposable-relay.md)
describes the once-installed routes for independently sealed tasks on the
disposable documentation repository.

Use `--status-file /srv/daf/private/mission-control/standing-relay.json` on the
operator's `run` command to retain its latest recorded outcome for Mission
Control. The file contains the repository, candidate, verdict and any verified
run and publication details. The operator replaces the file atomically with
mode `0640`. Use a private directory. If the viewer uses a separate identity,
use a set-group-ID directory with a group shared by the operator and viewer.
Mount that directory read-only for Mission Control and set
`DAF_STANDING_RELAY_FILE` to the file's path inside the viewer. Snapshot write
failures appear on stderr and the operator returns its original verdict.

If a dispatch reply is lost, the journal permits only readback of its
original run. The optional fixed export-recovery route can recover a
completed native result from that reservation. If a push reply is lost
and main already matches, the operator verifies the retained receipt and
decision against its publication intent and returns the original run,
attempt and job. If main points to another commit, it returns
`base_moved` and preserves the current ref. A matching ref without a
publication intent does not establish a successful task.

## Private inputs and routes

Use a protected directory outside the public checkout for
`approval-packet.json`, `approval.json`, `candidate.bundle`,
`collector.pem` and `routes.json`. The same directory retains the
SQLite journal, original observation and collector receipt. Use a
different directory for each sealed task. Keep the signing keys in the
existing observer, approver and collector custody.

The operator installs the following fixed executable argument vectors
in `routes.json`. The sealed packet supplies the proposal and approval
scope. The separate route file supplies local credentials and routing,
and its digest is locked to the journal on first use.

| Command | Required behaviour |
| --- | --- |
| `dispatch` | Invoke the sealed native command under the existing capacity lock and with a dedicated one-use HomeCI store. |
| `readback` | Authenticate to the host-key-pinned, forced-command exporter and emit the original JSON on stdout. A missing file is exit 1 with the exact `readback_missing_path` and `No such file or directory` on stderr. Authentication and transport failures stop the operator. |
| `recover_export` | Optional. Invoke only the fixed native `recover-export` action for the same reservation. The operator reads the original through the exporter again after this action. |
| `collect` | Pass the retained `observation.json` to the reviewed `collect_homeci_merge_receipt.py` under the isolated collector identity. Return the three signed receipt files under the private directory's `receipt` path. |
| `admit` | Deliver the verified inputs to the trusted Git service and emit its decision JSON. The service-side `live_repository_merge.py admit` command takes the private inputs, packet digest, protected bare repository and server-owned state. |

The other route fields are `https_url`, `tls_ca`, and
`publisher_secret`. Use a host-local HTTPS URL ending in
`/disposable-documentation.git`, the pinned CA file, and the
publisher's private credential file. Provision admission separately
from Git transport. The publisher may use the credential to push, and
the service account owns repository, hooks, decisions and active
policy. The publisher's filesystem access must not extend to those
paths. Install the commands from trusted operator configuration. They
are not supplied by the candidate or task.

## Review rehearsal

~~~sh
python3 -B scripts/rehearse_live_repository_merge.py \
  --evidence /tmp/disposable-merge-rehearsal.json
~~~

The rehearsal uses synthetic HomeCI observations and actual
authenticated Git HTTPS. Its first scenario loses both replies and
reopens the same journal. It checks that there was one dispatch, one
collection and one push. A separate scenario moves main at the update
boundary and verifies that the competing commit stays on main.

Before onboarding a repository, review a repository-specific policy
and authorise its exact runner and retained-evidence route. Confirm the
dispatch, original-export and receipt custody survive operator sign-out,
and qualify that repository's real server identity, forced-update
denial and compare-and-swap. The current policy and HTTPS client
admit only the disposable documentation repository.
