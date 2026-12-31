"""Arbitrate which ScrapeBinding may own a ServiceMonitor from saved Kubernetes JSON; never write."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

BINDING_API = "observability.example.com/v1alpha1"
MONITOR_API = "monitoring.coreos.com/v1"
DEFAULT_PATH = "/metrics"
DEFAULT_INTERVAL = "30s"
OWNER_LABEL = "observability.example.com/binding"

# Decisions that emit a write plan or confirm the desired state with nothing to do.
READY = {"create_child", "already_owned", "no_candidate"}


def obj(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def required_string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def timestamp(value, label):
    s = required_string(value, label)
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must carry a timezone")
    return s


def identity(binding):
    return {k: binding[k] for k in ("namespace", "name", "uid", "resourceVersion")}


def decision(name, **details):
    return {"decision": name, **details}


def parse_binding(value, index):
    label = f"bindings.items[{index}]"
    b = obj(value, label)
    if (b.get("apiVersion"), b.get("kind")) != (BINDING_API, "ScrapeBinding"):
        raise ValueError(f"{label} must be {BINDING_API} ScrapeBinding")
    m = obj(b.get("metadata"), f"{label}.metadata")
    for field in ("namespace", "name", "uid", "resourceVersion"):
        required_string(m.get(field), f"{label}.metadata.{field}")
    deleting = m.get("deletionTimestamp") is not None
    if deleting:
        timestamp(m["deletionTimestamp"], f"{label}.metadata.deletionTimestamp")

    spec = obj(b.get("spec"), f"{label}.spec")
    if set(spec) != {"monitorName", "selector", "endpoint"}:
        raise ValueError(f"{label}.spec must contain exactly monitorName, selector and endpoint")
    monitor_name = required_string(spec["monitorName"], f"{label}.spec.monitorName")

    selector = obj(spec["selector"], f"{label}.spec.selector")
    if set(selector) != {"matchLabels"}:
        raise ValueError(f"{label}.spec.selector must contain exactly matchLabels")
    match_labels = obj(selector["matchLabels"], f"{label}.spec.selector.matchLabels")
    if not match_labels:
        raise ValueError(f"{label}.spec.selector.matchLabels must not be empty")
    for key, val in match_labels.items():
        required_string(key, f"{label} matchLabels key")
        required_string(val, f"{label}.spec.selector.matchLabels.{key}")

    endpoint = obj(spec["endpoint"], f"{label}.spec.endpoint")
    if not set(endpoint) <= {"port", "path", "interval"} or "port" not in endpoint:
        raise ValueError(f"{label}.spec.endpoint takes port and optionally path and interval")
    port = required_string(endpoint["port"], f"{label}.spec.endpoint.port")
    path = required_string(endpoint.get("path", DEFAULT_PATH), f"{label}.spec.endpoint.path")
    interval = required_string(endpoint.get("interval", DEFAULT_INTERVAL), f"{label}.spec.endpoint.interval")

    return {
        "namespace": m["namespace"],
        "name": m["name"],
        "uid": m["uid"],
        "resourceVersion": m["resourceVersion"],
        "deleting": deleting,
        "monitorName": monitor_name,
        "matchLabels": {k: match_labels[k] for k in sorted(match_labels)},
        "endpoint": {"port": port, "path": path, "interval": interval},
    }


def parse_monitor_read(value):
    read = obj(value, "monitorRead")
    target = obj(read.get("target"), "monitorRead.target")
    if set(target) != {"namespace", "name"}:
        raise ValueError("monitorRead.target must contain namespace and name")
    key = tuple(required_string(target[k], f"monitorRead.target.{k}") for k in ("namespace", "name"))
    state = read.get("state")
    if state in ("notFound", "failed") and set(read) == {"state", "target"}:
        return key, state, None
    if state == "found" and set(read) == {"state", "target", "object"}:
        resource = obj(read["object"], "monitorRead.object")
        if (resource.get("apiVersion"), resource.get("kind")) != (MONITOR_API, "ServiceMonitor"):
            raise ValueError(f"monitorRead.object must be {MONITOR_API} ServiceMonitor")
        meta = obj(resource.get("metadata"), "ServiceMonitor.metadata")
        for field in ("namespace", "name", "uid", "resourceVersion"):
            required_string(meta.get(field), f"ServiceMonitor.metadata.{field}")
        refs = meta.get("ownerReferences", [])
        if not isinstance(refs, list):
            raise ValueError("ServiceMonitor.metadata.ownerReferences must be an array")
        return key, state, {
            "namespace": meta["namespace"],
            "name": meta["name"],
            "uid": meta["uid"],
            "resourceVersion": meta["resourceVersion"],
            "ownerReferences": [obj(ref, "owner reference") for ref in refs],
        }
    raise ValueError("monitorRead must be found with an object, notFound, or failed")


def parse_frame(value):
    frame = obj(value, "observation frame")
    if set(frame) != {"target", "bindings", "monitorRead"}:
        raise ValueError("an observation frame must contain exactly target, bindings and monitorRead")
    target = obj(frame["target"], "target")
    if set(target) != {"namespace", "name"}:
        raise ValueError("target must contain namespace and name")
    target_key = (required_string(target["namespace"], "target.namespace"),
                  required_string(target["name"], "target.name"))

    listing = obj(frame["bindings"], "bindings")
    if set(listing) != {"complete", "items"}:
        raise ValueError("bindings must contain exactly complete and items")
    if not isinstance(listing["complete"], bool):
        raise ValueError("bindings.complete must be a boolean")
    if not isinstance(listing["items"], list):
        raise ValueError("bindings.items must be an array")
    items = [parse_binding(v, i) for i, v in enumerate(listing["items"])]
    return target_key, listing["complete"], items, parse_monitor_read(frame["monitorRead"])


def summary(binding):
    return identity(binding)


def controller_ref_ok(ref):
    return (ref.get("apiVersion") == BINDING_API and ref.get("kind") == "ScrapeBinding"
            and ref.get("controller") is True)


def ref_summary(ref):
    return {
        "apiVersion": ref.get("apiVersion"),
        "kind": ref.get("kind"),
        "name": ref.get("name"),
        "uid": ref.get("uid"),
        "controller": ref.get("controller"),
    }


def child_key_ok(child, target_key):
    return (child["namespace"], child["name"]) == target_key


def owner_absent(target_key, ref, items, child):
    """Classify a monitor owner that no live claimant accounts for."""
    ref_name, ref_uid = ref.get("name"), ref.get("uid")
    same_name = [b for b in items if b["namespace"] == target_key[0] and b["name"] == ref_name]
    if same_name:
        if all(b["uid"] == ref_uid for b in same_name):
            return decision("blocked", reason="foreign_owner", owner=ref_summary(ref),
                            child=identity(child))
        return decision("blocked", reason="stale_owner_uid", owner=ref_summary(ref),
                        child=identity(child))
    same_uid = [b for b in items if b["uid"] == ref_uid]
    if same_uid:
        return decision("blocked", reason="ambiguous_identity", owner=ref_summary(ref),
                        detail="owner uid belongs to a differently named binding")
    return decision("blocked", reason="orphaned_child", owner=ref_summary(ref),
                    child=identity(child))


def arbitrate(frame):
    target_key, complete, items, (read_key, state, child) = parse_frame(frame)
    if read_key != target_key:
        return decision("blocked", reason="unexpected_read_target")

    # A snapshot with two versions of one binding, or one UID under two names, cannot
    # be reasoned about: the caller must present a single consistent listing.
    by_key, by_uid = {}, {}
    for b in items:
        key = (b["namespace"], b["name"])
        if key in by_key:
            if by_key[key] != b:
                return decision("blocked", reason="ambiguous_identity",
                                detail=f"two different bindings named {key[0]}/{key[1]}")
            continue
        if b["uid"] in by_uid:
            return decision("blocked", reason="ambiguous_identity",
                            detail=f"uid {b['uid']} appears under two binding names")
        by_key[key] = b
        by_uid[b["uid"]] = b
    items = list(by_key.values())

    if not complete:
        return decision("list_incomplete")

    claimants = sorted((b for b in items
                        if b["namespace"] == target_key[0] and b["monitorName"] == target_key[1]),
                       key=lambda b: (b["name"], b["uid"]))
    eligible = [b for b in claimants if not b["deleting"]]
    terminating = [b for b in claimants if b["deleting"]]

    if len(eligible) > 1:
        return decision("conflict", contenders=[summary(b) for b in eligible],
                        terminating=[summary(b) for b in terminating])
    if terminating:
        return decision("blocked", reason="owner_terminating",
                        claimants=[summary(b) for b in claimants])

    if not claimants:
        if state == "failed":
            return decision("read_inconclusive")
        if state == "notFound":
            return decision("no_candidate")
        if not child_key_ok(child, target_key):
            return decision("blocked", reason="unexpected_child_key")
        refs = child["ownerReferences"]
        if not refs:
            return decision("blocked", reason="unowned_child", child=identity(child))
        if len(refs) > 1:
            return decision("blocked", reason="shared_ownership", child=identity(child),
                            owners=[ref_summary(r) for r in refs])
        ref = refs[0]
        if not controller_ref_ok(ref):
            return decision("blocked", reason="foreign_owner", owner=ref_summary(ref),
                            child=identity(child))
        return owner_absent(target_key, ref, items, child)

    winner = eligible[0]
    if state == "failed":
        return decision("read_inconclusive")
    if state == "notFound":
        return decision("create_child", action={
            "ownerGuard": identity(winner),
            "request": {
                "method": "POST",
                "path": f"/apis/{MONITOR_API}/namespaces/{target_key[0]}/servicemonitors",
            },
            "object": {
                "apiVersion": MONITOR_API,
                "kind": "ServiceMonitor",
                "metadata": {
                    "namespace": target_key[0],
                    "name": target_key[1],
                    "labels": {OWNER_LABEL: winner["name"]},
                    "ownerReferences": [{
                        "apiVersion": BINDING_API,
                        "kind": "ScrapeBinding",
                        "name": winner["name"],
                        "uid": winner["uid"],
                        "controller": True,
                        "blockOwnerDeletion": True,
                    }],
                },
                "spec": {
                    "selector": {"matchLabels": dict(winner["matchLabels"])},
                    "endpoints": [dict(winner["endpoint"])],
                },
            },
        })

    if not child_key_ok(child, target_key):
        return decision("blocked", reason="unexpected_child_key")
    refs = child["ownerReferences"]
    if not refs:
        return decision("blocked", reason="unowned_child", child=identity(child))
    if len(refs) > 1:
        return decision("blocked", reason="shared_ownership", child=identity(child),
                        owners=[ref_summary(r) for r in refs])
    ref = refs[0]
    if not controller_ref_ok(ref):
        return decision("blocked", reason="foreign_owner", owner=ref_summary(ref),
                        child=identity(child))
    if ref.get("uid") == winner["uid"] and ref.get("name") == winner["name"]:
        return decision("already_owned", owner=summary(winner), child=identity(child))
    if ref.get("uid") == winner["uid"]:
        return decision("blocked", reason="ambiguous_identity", owner=ref_summary(ref),
                        detail="owner uid matches the claimant under a different name")
    if ref.get("name") == winner["name"]:
        return decision("blocked", reason="stale_owner_uid", owner=ref_summary(ref),
                        child=identity(child))
    return decision("blocked", reason="foreign_owner", owner=ref_summary(ref),
                    child=identity(child))


def review(trace):
    trace = obj(trace, "trace")
    if set(trace) not in ({"observed"}, {"observed", "beforeWrite"}):
        raise ValueError("trace must contain observed and optionally beforeWrite")
    initial = arbitrate(trace["observed"])
    if "beforeWrite" not in trace:
        return initial
    if "action" not in initial:
        raise ValueError("beforeWrite requires an initial action")
    latest = arbitrate(trace["beforeWrite"])
    # Any change in the saved observations invalidates the whole plan, including a
    # fresher action: a new arbitration can plan from the new snapshot instead.
    if latest != initial:
        return decision("plan_stale", priorDecision=initial["decision"],
                        freshDecision=latest["decision"])
    return {**initial, "writePoint": "matched_saved_observation"}


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def no_nonfinite(value):
    raise ValueError(f"invalid JSON constant: {value}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", help="saved JSON trace path or - for stdin")
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read() if args.trace == "-" else Path(args.trace).read_bytes()
        result = review(json.loads(raw, object_pairs_hook=no_duplicates, parse_constant=no_nonfinite))
    except (OSError, ValueError) as exc:
        print(f"Invalid trace: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(json.dumps(result, indent=2).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()
    return 0 if result["decision"] in READY else 1


if __name__ == "__main__":
    sys.exit(main())
