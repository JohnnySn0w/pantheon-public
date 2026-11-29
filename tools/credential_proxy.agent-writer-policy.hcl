# OpenBao policy `pantheon-agent-credential-writer` (ORG-107 amendment A-1/A-2, T-6590).
# Attached to agent identities. One KV v2 mount, `pantheon-creds`, two prefixes:
#   reserved/<svc>/<purpose>       credentials only the operator enters or changes
#   agent-managed/<svc>/<purpose>  credentials agents acquire and rotate, WRITE-ONLY
#
# T-6591 closes the direct writer. All acquisition now crosses the credential
# proxy's kernel-identity, audit, CAS, receipt, and per-version marker path.
# Explicit denies are load-bearing because OpenBao policies otherwise compose as
# a union: an accidental stacked grant must not reopen any direct mutation/read path.
path "pantheon-creds/data/*" {
  capabilities = ["deny"]
}
path "pantheon-creds/metadata/*" {
  capabilities = ["deny"]
}
path "pantheon-creds/subkeys/*" {
  capabilities = ["deny"]
}
path "pantheon-creds/delete/*" {
  capabilities = ["deny"]
}
path "pantheon-creds/undelete/*" {
  capabilities = ["deny"]
}
path "pantheon-creds/destroy/*" {
  capabilities = ["deny"]
}
