# ADR 002: PostgreSQL and replaceable local object storage

Accepted for local MVP. PostgreSQL 17 holds all durable workflow state and the queue.
Database constraints bind source, candidate and job workspace pairs. Query boundaries
also enforce workspace ownership.

The application bundles an ordered, append-only list of SQL migrations.
The runner checks every applied SHA-256 against the corresponding file before
running pending SQL and serializes startup migrations with a PostgreSQL advisory
transaction lock. Pending SQL and its history entries commit together. Migration 001
retains its original bytes and history entry. Append trusted SQL that runs inside
one transaction when extending the schema.

LocalObjectStore implements opaque keys, restricted path resolution and cleanup. Files
are streamed through authenticated byte-range endpoints, never static/public URLs.
Local upload streams into a private attempt directory beneath the authenticated
workspace. After validation, probing and hashing, the uploader reserves the
new source directory exclusively and hard-links the closed staging file into
the final master path on the same filesystem. Promotion fails if the source
directory is already present. The stage is discarded before the source
transaction starts. Only the attempt that reserved a destination can clean
it up after a proven failure, and uncertain commits preserve the master.

S3/R2 presigned uploads, resumable transfer and lifecycle rules remain future
work. Local promotion uses the filesystem's atomic link operation. Recovery of
abandoned attempts after a process crash remains separate.

Raw data defaults to seven days; approved rendered outputs are retained until source
deletion. Failed cleanup remains retryable. Production backups need separate retention.
