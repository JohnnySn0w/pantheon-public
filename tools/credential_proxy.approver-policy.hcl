# OpenBao policy `pantheon-credproxy-approver` (ORG-107 B2, T-6402).
# Attached to the operator's userpass identity only; no agent or service identity
# holds it. This is the only path that can mint an approval record.
path "pantheon-credproxy-approvals/data/*" {
  capabilities = ["create", "update", "read"]
}
