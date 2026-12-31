# Kubernetes Lab 18: ScrapeBinding ownership arbitration

[Lab 17](https://github.com/invisiblemonsters/kube-lab-17-guarded-finalizer-cleanup) assumed one binding per ServiceMonitor. Real clusters drift the other way: two `ScrapeBinding` objects can name the same ServiceMonitor, and a reconciler that writes anyway makes the two fight over the same child. This lab adds the decision step in front of the write: from a saved snapshot of bindings and the ServiceMonitor read, decide whether exactly one binding may own that monitor, or refuse and say why.

The rule is fail-closed. A write is planned only when the binding listing is complete, exactly one claimant is not being deleted, and the monitor read confirms either absence or ownership by that same UID. Every other combination returns a named blocker with no action.

## Run it

Python 3.11+, standard library only. No cluster, kubeconfig, or Prometheus calls.

```sh
python arbitrate.py examples/create-plan.json
python arbitrate.py examples/conflict.json
python arbitrate.py examples/already-owned.json
python arbitrate.py examples/write-point.json
python -m unittest discover -s tests -v
```

Exit codes: **0** for a planned create, an already-owned monitor, or no claimant; **1** for a conflict, an incomplete listing, an inconclusive read, a blocker, or a stale plan; **2** for malformed input. JSON can also be read from stdin with `python arbitrate.py -`.

## Saved trace contract

A trace is `{"observed": <frame>}`, optionally with `"beforeWrite": <frame>`. A frame is exactly `target`, `bindings`, `monitorRead`.

- `target` is `{namespace, name}` of the one ServiceMonitor under consideration. The read must have been made for that exact key.
- `bindings` is `{complete, items}`. `complete` is a boolean stating whether `items` is a full listing of the namespace's bindings or a possibly stale cache page. `items` holds `observability.example.com/v1alpha1` `ScrapeBinding` objects: explicit `metadata.namespace`, `name`, `uid`, `resourceVersion`, optional `deletionTimestamp`, and `spec` with exactly `monitorName`, `selector.matchLabels` (non-empty; `matchExpressions` is rejected rather than ignored) and `endpoint` (`port` required, `path` defaults to `/metrics`, `interval` to `30s`). Unlike Lab 17, the child name is an explicit `spec.monitorName` so several bindings can collide on one monitor.
- `monitorRead` is `{state, target}` with `state` one of `notFound`, `failed`, or `found` (plus `object`, a `monitoring.coreos.com/v1` `ServiceMonitor` with explicit identity and version metadata). `failed` covers timeouts, forbidden, and other inconclusive reads, not a 404.

## Decisions

- `create_child` — one eligible claimant, monitor confirmed absent. The plan is a POST of the ServiceMonitor with the claimant's selector and endpoint, an `observability.example.com/binding` owner label, a controller owner reference by UID, and an `ownerGuard` echoing the claimant's namespace, name, UID, and resource version. A create request cannot carry a precondition on the parent, so the caller must still re-read the binding right before the POST.
- `already_owned` — the monitor's sole owner reference is a ScrapeBinding with the claimant's name and UID. No action; this lab does not compare spec drift (Lab 14 covers that).
- `no_candidate` — no binding names this monitor and it is absent. Nothing to do.
- `conflict` — two or more non-deleting claimants, listed sorted by name. The tool never picks a winner: ownership is resolved by an operator removing or retargeting a binding, not by a tie-break a reconciler invents. Conflicts are reported even when the monitor already exists or the read failed.
- `blocked` with `reason`:
  - `owner_terminating` — some claimant has a deletionTimestamp; nobody writes while cleanup may be in flight.
  - `list_incomplete` — `complete: false`. An incomplete listing cannot prove there is no second claimant.
  - `unowned_child` — the monitor has no owner references; it is not adopted.
  - `shared_ownership` — more than one owner reference.
  - `foreign_owner` — the controller reference is not a ScrapeBinding, is not `controller: true`, or names a binding that exists but does not claim this monitor.
  - `stale_owner_uid` — the reference has the claimant's name but a different UID (the binding was deleted and recreated); the monitor belongs to the dead incarnation.
  - `orphaned_child` — no claimant, and the owner UID appears nowhere in the complete listing.
  - `ambiguous_identity` — the snapshot carries two different bindings under one namespace/name, one UID under two names, or an owner UID matching a claimant under a different name. Byte-identical duplicate entries are collapsed.
  - `unexpected_read_target` / `unexpected_child_key` — the read was for, or returned, a different key than `target`.
- `read_inconclusive` — the read failed and nothing decided the question first.
- `plan_stale` — `beforeWrite` is supplied but re-arbitrating from it yields anything different: a new claimant, a vanished claimant, a bumped resource version, a changed endpoint, or a monitor appearing with another owner. Only a matching re-arbitration returns the plan with `writePoint: matched_saved_observation`. `beforeWrite` on a decision without an action is malformed input.

## Boundaries

This reads saved JSON. It does not list, watch, create, patch, or delete anything, and it is not an admission controller. Listing completeness, the read's freshness, and the write-point match are claims made by the saved inputs, not guarantees. A real reconciler still needs its own informer, must stop creating children once a binding starts deleting, must re-check the binding before the POST, and must handle an unknown create outcome (Lab 16). Lab 17's finalizer workflow should run only after the ownership question here is settled. The ServiceMonitor schema is modeled minimally (selector, one endpoint); fields the binding does not own are out of scope.

MIT licensed.
