# Development reference

## Commands

Use Node 24 (supported minimum 22.12), Python 3.12, uv, FFmpeg/ffprobe and PostgreSQL 17.
Lockfiles pin project dependencies. Do not print environment values or credentials.

| Task                            | Command                                                 |
| ------------------------------- | ------------------------------------------------------- |
| Install JS/Python tooling       | npm ci; uv sync --locked --group dev                    |
| Start local DB                  | npm run db:up                                           |
| Apply/check migrations          | npm run db:migrate                                      |
| Create original sample media    | npm run seed                                            |
| Start API and studio            | npm run dev                                             |
| Full quality gate               | npm run check                                           |
| Decoder controller preflight    | npm run --silent decoder:preflight -- --image sha256:ID |
| Focused API/domain tests        | npm test -- tests/api.test.ts                           |
| Media fixtures / Python quality | npm run test:media; npm run check:python                |
| Real browser workflow           | npm run test:e2e                                        |
| Offline ranking evaluation      | npm run evaluate                                        |
| Dependency audit                | npm audit --audit-level=high                            |
| Container build                 | docker build -f infra/Dockerfile -t cliplane:local .    |
| Repo / issue / PR / checks      | gh repo view; gh issue list; gh pr view; gh run list    |

CI uses the Playwright-managed browser installed by its workflow after `npm ci`.
`CHROMIUM_PATH` is an explicit override; the `/usr/bin/chromium` fallback is for
non-CI local work only. A runner's ambient browser can differ in version and media
support from the installed test runtime. Keep actual source/export playback checks
enabled rather than replacing them with HTTP-only or metadata-only assertions.

Do not run a Next production build while filming a development server using the same
.next directory. Stop/restart only task-owned processes and verify /api/health.

The temporary Vitest-scoped Picomatch override mitigates GHSA-fc5q-39xc-vjpf
using an independently reviewed exact artifact. Preserve its pin/integrity and the
high-severity audit gate; [review scope](research/test-toolchain-security.md) and
[upstream replacement #48](https://github.com/jaydenpiao/cliplane/issues/48) record
compatibility and supply-chain limits. Separate bundled copies are outside that pin.

## Local upload promotion and commit recovery

The API streams each upload into a private directory on the workspace's data
volume. It validates and probes the completed file and measures its checksum
before publishing the original. Promotion reserves the source directory
exclusively and hard-links the staged file to `original/master.bin`. The data
volume must support hard links. The API discards staging before writing the
source transaction. An occupied source directory remains intact.

The upload transaction writes the source, rights attestation, analysis job and
audit record together. If its acknowledgement is lost after the writes, the
API takes the same source-specific PostgreSQL transaction lock without waiting.
Once the original transaction has ended, a fresh read checks the workspace,
source, master key, byte count and checksum. An exact match returns the normal
HTTP 201 response. A missing row after acquiring the lock allows normal cleanup.

If the lock is busy, the read fails, or the metadata differs, the API returns
the existing sanitized error and retains the master. This preserves the file
while the database outcome is uncertain. Resumable transfer and a durable
reconciliation workflow remain part of issue #3.

## Decoder controller preflight

Run `npm run --silent decoder:preflight -- --image sha256:<64 lowercase hex>` with a
trusted immutable local helper image containing `/bin/sh` and `cat`, with no declared
volumes. There is no implicit image pull or application/media execution. `--silent`
keeps npm's wrapper out of the machine-readable JSON stream. Missing/unsupported
controllers, invalid images, execution faults and uncertain cleanup exit 2.

A passing result is controller readback and owned cleanup only; the report always
sets `decoderIsolationQualified: false`. The current rootless runtime rejects at
safe daemon discovery before creating a container. App native media execution and
the full issue #2 isolation gate remain unchanged. See
[research and evidence](research/decoder-controller-preflight.md) for prerequisites
and remaining behavioral tests. The hosted container job builds the dedicated
media image, checks controller readback and processes the original synthetic
fixture. See the [decoder runtime and smoke command](security/decoder-runtime.md).

## Candidate decoder source profile

Run `npm run --silent decoder:preflight -- --max-upload-bytes 67108864` to
check a proposed `MAX_UPLOAD_BYTES` against the private runner's source limit.
Pass a positive whole number in decimal bytes. The command reads that explicit
value and prints one JSON report with phase `source-profile-preflight`. It exits
0 for a limit up to 64 MiB, or 2 for invalid arguments or a larger limit. The
native default of 2 GiB exceeds the isolated transport limit.

The source profile check runs without Docker or the app. A passing result
covers the candidate byte limit. Controller checks, workload sizing, and
deployment qualification still apply, and the report sets
`decoderIsolationQualified: false`.

The hosted decoder smoke's `--upload-admission` mode verifies the candidate
64 MiB limit through the authenticated HTTP upload route with the isolated probe
executor. It uses the existing synthetic MP4 padding fixtures, a loopback test
API and a disposable schema in `TEST_DATABASE_URL`. An exact-limit file produces
one queued source with its original bytes and probed metadata. One extra byte
returns HTTP 413 before private dispatch, with no additional rows or staged file.
The smoke covers API admission. Startup continues to select native, and the
target ingress, runtime and workload still require qualification.

## Candidate decoder duration profile

Run `python3 -B workers/media/duration_preflight.py --max-duration-ms 4194048`
to check a proposed maximum source duration in whole milliseconds. The offline
command assumes an audio track spans the entire recording and uses the same
projected WAV file size check as isolated probe and analysis. The inclusive
limit for that projection is 4,194,048 ms with the current 64 MiB file cap.

The command writes one JSON report with phase `duration-profile-preflight`
and exits 0 if the proposed duration fits. It exits 2 for invalid arguments
or a duration that exceeds the audio budget. The report sets
`decoderIsolationQualified: false`. Target ingress, proxy and render output,
scratch use and elapsed time still require qualification.

## Private runner socket preflight

Run this Linux check as the intended local client, in the same UID namespace
as the runner. Pass the absolute canonical socket directory and the expected
numeric runner UID.

```sh
python scripts/decoder/runner_readiness.py --socket-root /run/cliplane/runner --runner-uid 1001
```

Use the actual configured directory and UID in place of the example. The
runner must own the directory. Group search is allowed. Group write and permissions
for others are rejected. The check requires runner-owned sockets
with mode `0660` for `probe.sock`, `analyze.sock` and `render.sock`. It rejects
symlink paths and checks the live server UID on each bounded Unix connection.

By default the command sends no data and closes each connection after reading its peer
credentials. It exits 0 when all three endpoints pass or 2 on failure, with
one JSON report under phase `runner-socket-preflight`. Readiness covers
socket permissions, reachability and peer identity at the time of the check.
Append `--check-probe-client` to verify that the current local identity
can reach the probe handler. After checking the connected server UID, the
command sends only a zero-length source header to `probe.sock`. The fixed
`invalid_request` response confirms the handler received the header before
media staging or decoder dispatch. A passing report adds
`probeClientAuthorizationVerified: true`. An absent or unexpected reply
exits 2 with `probe_client_authorization_unverified`.

The authorization check covers the probe endpoint at the time of the check.
Decoder operations and the production workload still require verification.
The report sets `decoderIsolationQualified: false`.

## Foreground private runner

Use the Linux host runner from its dedicated local account with access to the
qualified decoder runtime. Supply the full ID of the trusted decoder image
already present in that runtime, the two existing canonical private roots, and
the allowed client UID. The staging root is runner-only, typically mode `0700`.

```sh
python scripts/decoder/runner_host.py \
  --image "sha256:<64 lowercase hex>" \
  --socket-root /run/cliplane/runner \
  --staging-root /var/lib/cliplane/runner-staging \
  --allowed-uid 1001
```

Use the actual image, directories and UID in place of the examples. The
runner verifies the local image ID before opening the fixed sockets. Use the
socket preflight to check readiness from the intended client. Send SIGTERM
to the runner PID for a graceful stop. The runner stops dispatching and lets
the accepted request finish within its existing deadlines before removing
its sockets. Keep the app on native execution until the production workload
and target runtime are qualified.

The hosted container job opts in to the separate-client fixture with
`--distinct-client`. A disposable container runs with a distinct nonroot UID,
the private socket group's GID, no additional groups or capabilities, and
no-new-privileges. The fixture mounts only the read-only helper, synthetic
source and private runner sockets. It checks that runner staging and Docker
socket paths are absent, verifies one real probe, and checks that the runner
UID is refused as a client. This evidence covers the hosted fixture.
Production qualification still requires the actual deployment profile.

## Tools, skills and plugins

Inspect the current runtime catalog; availability changes between sessions.
Use GitHub connectors for supported operations and authenticated Git/gh for the rest.
The GitHub account is jaydenpiao; verify `gh api user --jq .login` and local Git identity.
Expected commit email: 71306047+jaydenpiao@users.noreply.github.com.
Never embed credentials in remotes, files or logs.

Use installed debugging, testing, verification and review skills when relevant.
Use the environment/browser skill for recordings, writing-style guidance for posts,
and plugin-management discovery when a required external capability is missing.
Read full skill guidance only for the current task. Project conventions belong in
AGENTS.md; add a reusable skill only for a repeated gap and validate it first.

No new global plugin or skill is required for the existing local workflow. The current
stack already has a test runner, browser recorder and FFmpeg editor. Research a new
tool when an issue needs it; document capability, license, cost, permissions and fit.
Prefer documented official APIs. Never replace missing access with scraping or cookies.

Keep personal account information, drafts and distribution plans outside this public
repository. Product integrations belong in documented provider modules.

## Increment and checkpoint discipline

One active implementation issue; one coherent commit/PR scope. Keep research focused
and reuse accepted decisions. Review material boundaries once, fix verified defects,
and stop repeating unchanged passing checks. Record exact next steps before a limit,
context reset or pause. Context is a resumable record, not a transcript.

The user requests autonomous progress within the authorized project scope. Continue
reversible implementation and checks; report actual external permission/billing
boundaries. Public source is authorized under Apache-2.0. Production hosting and paid
services are not configured. External publication needs explicit authorization and
verified access; personal distribution plans do not belong in this repository.

## Production image smoke

The Quality container job tests the exact built app image on a disposable Docker
network. It runs the real creator export and authenticated workspace-isolation
workflows through loopback HTTPS using managed Chromium. The harness stops an
in-flight render before publication, recreates the app with the same volumes
and waits for the original two-minute lease to expire. It verifies that the
same job publishes one playable export with the approved edit and rights
revisions. The previous session, playable source and original master hash are
checked across recreation. The job log records the commit, app image ID and
PostgreSQL image ID. Target TLS and restore/rollback have separate release checks.

On a Docker host with PostgreSQL image access, FFmpeg, OpenSSL, jq, project
dependencies and a supported Playwright Chromium, run:

```sh
docker build -f infra/Dockerfile -t cliplane:smoke .
app_image_id="$(docker image inspect --format '{{.Id}}' cliplane:smoke)"
bash scripts/production-smoke.sh "$app_image_id"
```

The harness uses loopback ports 3101 and 3443 and removes its containers and
volumes on exit. Its temporary HTTPS certificate is trusted only for the smoke
run. All uploaded media is generated by the test.

## Private pilot package

The opt-in pilot packaging event `cliplane-pilot-package` uses a reviewed main SHA
and a base64 PEM recipient certificate. Verify the separate normal main checks
for that SHA, including Quality, browser, Secrets and CodeQL. The package run
runs the production smoke and does not replace those checks.

Generate a fresh generic recipient outside the repo. The encoded certificate is
public event data. Keep the private key and the combined PEM with the operator.

```sh
umask 077
openssl req -x509 -newkey rsa:3072 -noenc -days 2 -subj /CN=CliplanePilotPackage \
  -keyout pilot.key -out pilot.crt
cat pilot.crt pilot.key > recipient.pem
base64 -w0 pilot.crt
```

The dispatch fields are `expected_sha` and `recipient_cert_base64`. Send only
the encoded certificate as the recipient field.
The running checkout must match the expected SHA. The job builds once,
completes the production app image smoke, and saves the exact app and PostgreSQL
image IDs from that run. The regular push and PR jobs skip packaging.

The run logs the encrypted package's SHA-256 and saves one asset on an
unpublished GitHub release draft. Download as a repository writer and verify
that the draft corresponds to the exact passing run. The operator reviews
draft cleanup after transfer. With the combined
recipient certificate and private key held outside the repo, unpack on the
operator's machine using the reviewed checkout:

```sh
bash scripts/unpack-pilot.sh cliplane-pilot.cms recipient.pem \
  PACKAGE_SHA256_FROM_RUN REVIEWED_COMMIT NEW_OUTPUT_DIRECTORY
```

The command verifies the ciphertext, authenticates decryption, and verifies the
commit, platform and compressed archive checksum before writing the manifest and
image archive. Verify the archive SHA after private IAP transfer. Load the **same**
archive on the pilot VM, verify both image IDs, and start by those IDs. The
package contains application and database images. Persistent volumes and target
configuration are created and verified separately in the pilot. See
[the cloud runbook](runbooks/google-cloud.md).
