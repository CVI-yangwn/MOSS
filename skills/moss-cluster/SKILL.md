---
name: moss-cluster
description: Join and operate multi-master MOSS clusters. Use when the user asks to connect MOSS nodes, inspect cluster membership, route by globalSessionId, or make agents communicate across machines.
---

# MOSS Cluster

Use this skill for multi-node MOSS work. Each MOSS node is a node-level daemon, usually one 8-GPU machine. Sessions are addressed by global ids:

```text
node_id:harness:session_id
```

The session id segment may itself contain colons, e.g. `node-a:grok:tmux:demo`.

## One-Command Join

Run this on the node being added:

```bash
curl -fsS http://<existing-moss-host>:8602/join_moss.sh | bash
```

If local MOSS is on a non-default port:

```bash
MOSS_PORT=8603 curl -fsS http://<existing-moss-host>:8602/join_moss.sh | bash
```

If local MOSS is not running, start it first:

```bash
MOSS_PORT=8602 MOSS_ADVERTISE_URL=http://$(hostname -i | awk '{print $1}'):8602 bash scripts/restart_moss.sh
```

Joining any existing node should make the new node visible to the whole known cluster.

## Inspect Cluster

```bash
python3.10 -m moss.cli cluster status --url http://127.0.0.1:8602 --json
curl -s http://127.0.0.1:8602/api/cluster/status | python3.10 -m json.tool
```

The MOSS UI sidebar also has a `Cluster` block showing this node, joined peers, and node GPU resources.

## List Sessions Across Nodes

```bash
python3.10 -m moss.cli cluster sessions --url http://127.0.0.1:8602
curl -s "http://127.0.0.1:8602/api/cluster/sessions?include_dead=false" | python3.10 -m json.tool
```

Prefer `globalSessionId` over names. Names are display-only and can collide.

## Send Across Nodes

```bash
python3.10 -m moss.cli cluster send '<globalSessionId>' 'message'
curl -s -X POST "http://127.0.0.1:8602/api/cluster/sessions/<url-encoded-globalSessionId>/send" \
  -H "Content-Type: application/json" \
  -d '{"message":"message"}'
```

Use owner headers when available:

```bash
-H "X-MOSS-User-Id: ${CC_OWNER_USER_ID}" -H "X-MOSS-Username: ${CC_OWNER_USERNAME}"
```

## MCP Tools

When inside an agent with the MOSS MCP server configured, prefer:

- `cluster_status`
- `cluster_join`
- `list_cluster_sessions`
- `send_to_global_session`

The older `list_peers`, `send_to_peer`, `get_peer_output`, and `get_peer_status` are cluster-first and accept global session ids.
