# OpenBao policy `pantheon-credential-proxy` (ORG-107 B2, T-6402).
# Attached to the proxy AppRole only. Credential reads plus CAS-bound writes on
# agent-managed values, and read-only approval records. No reserved/legacy write,
# no list/delete/destroy, no other mount, no sys/ access.
path "pantheon-creds/data/*" {
  capabilities = ["read"]
}

path "pantheon-creds/data/agent-managed/*" {
  capabilities = ["create", "read", "update"]
}

path "pantheon-credproxy-approvals/data/*" {
  capabilities = ["read"]
}
