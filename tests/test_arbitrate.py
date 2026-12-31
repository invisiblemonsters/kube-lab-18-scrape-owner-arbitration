import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import arbitrate  # noqa: E402

BINDING_API = "observability.example.com/v1alpha1"
MONITOR_API = "monitoring.coreos.com/v1"
NS = "demo"
TARGET_NAME = "checkout-metrics"


def binding(name="checkout", uid=None, version="rv-1", monitor=TARGET_NAME, namespace=NS,
            deleting=False, labels=None, endpoint=None):
    spec_endpoint = {"port": "web"}
    if endpoint:
        spec_endpoint.update(endpoint)
    meta = {
        "namespace": namespace,
        "name": name,
        "uid": uid or f"uid-{name}",
        "resourceVersion": version,
    }
    if deleting:
        meta["deletionTimestamp"] = "2026-01-01T09:00:00Z"
    return {
        "apiVersion": BINDING_API,
        "kind": "ScrapeBinding",
        "metadata": meta,
        "spec": {
            "monitorName": monitor,
            "selector": {"matchLabels": labels or {"app": name}},
            "endpoint": spec_endpoint,
        },
    }


def monitor(name=TARGET_NAME, namespace=NS, uid="mon-uid-1", version="rv-m1", owners=None):
    meta = {"namespace": namespace, "name": name, "uid": uid, "resourceVersion": version}
    if owners is not None:
        meta["ownerReferences"] = owners
    return {"apiVersion": MONITOR_API, "kind": "ServiceMonitor", "metadata": meta,
            "spec": {"selector": {"matchLabels": {"app": "checkout"}}, "endpoints": [{"port": "web"}]}}


def owner_ref(name="checkout", uid="uid-checkout", controller=True, api=BINDING_API,
              kind="ScrapeBinding"):
    return {"apiVersion": api, "kind": kind, "name": name, "uid": uid,
            "controller": controller, "blockOwnerDeletion": True}


def frame(items=None, state="notFound", child=None, complete=True, target=None):
    read = {"state": state, "target": {"namespace": NS, "name": TARGET_NAME}}
    if state == "found":
        read["object"] = child if child is not None else monitor()
    return {
        "target": target or {"namespace": NS, "name": TARGET_NAME},
        "bindings": {"complete": complete, "items": list(items or [])},
        "monitorRead": read,
    }


def trace(observed, before=None):
    t = {"observed": observed}
    if before is not None:
        t["beforeWrite"] = before
    return t


def run_cli(payload, stdin=False):
    if stdin:
        proc = subprocess.run([sys.executable, str(ROOT / "arbitrate.py"), "-"],
                              input=json.dumps(payload).encode("utf-8"),
                              capture_output=True)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trace.json"
            path.write_bytes(json.dumps(payload).encode("utf-8"))
            proc = subprocess.run([sys.executable, str(ROOT / "arbitrate.py"), str(path)],
                                  capture_output=True)
    return proc


class CreateWhenAbsent(unittest.TestCase):
    def test_single_claimant_and_missing_monitor_plans_create(self):
        result = arbitrate.review(trace(frame([binding()])))
        self.assertEqual(result["decision"], "create_child")
        action = result["action"]
        self.assertEqual(action["ownerGuard"], {"namespace": NS, "name": "checkout",
                                                "uid": "uid-checkout", "resourceVersion": "rv-1"})
        self.assertEqual(action["request"]["method"], "POST")
        self.assertEqual(action["request"]["path"],
                         f"/apis/{MONITOR_API}/namespaces/{NS}/servicemonitors")
        obj = action["object"]
        self.assertEqual(obj["apiVersion"], MONITOR_API)
        self.assertEqual(obj["kind"], "ServiceMonitor")
        self.assertEqual(obj["metadata"]["namespace"], NS)
        self.assertEqual(obj["metadata"]["name"], TARGET_NAME)
        self.assertEqual(obj["metadata"]["labels"], {"observability.example.com/binding": "checkout"})
        self.assertEqual(obj["metadata"]["ownerReferences"], [{
            "apiVersion": BINDING_API, "kind": "ScrapeBinding", "name": "checkout",
            "uid": "uid-checkout", "controller": True, "blockOwnerDeletion": True,
        }])
        self.assertEqual(obj["spec"], {
            "selector": {"matchLabels": {"app": "checkout"}},
            "endpoints": [{"port": "web", "path": "/metrics", "interval": "30s"}],
        })

    def test_endpoint_overrides_and_label_order(self):
        b = binding(labels={"tier": "backend", "app": "checkout"},
                    endpoint={"path": "/stats", "interval": "15s"})
        result = arbitrate.review(trace(frame([b])))
        spec = result["action"]["object"]["spec"]
        self.assertEqual(spec["endpoints"], [{"port": "web", "path": "/stats", "interval": "15s"}])
        self.assertEqual(spec["selector"]["matchLabels"], {"app": "checkout", "tier": "backend"})
        self.assertEqual(list(spec["selector"]["matchLabels"]), ["app", "tier"])

    def test_binding_targeting_other_monitor_does_not_claim(self):
        result = arbitrate.review(trace(frame([binding(name="other", monitor="other-metrics")])))
        self.assertEqual(result["decision"], "no_candidate")

    def test_binding_in_other_namespace_does_not_claim(self):
        result = arbitrate.review(trace(frame([binding(namespace="staging")])))
        self.assertEqual(result["decision"], "no_candidate")

    def test_no_bindings_and_missing_monitor_is_noop(self):
        self.assertEqual(arbitrate.review(trace(frame([])))["decision"], "no_candidate")

    def test_winner_selected_ignoring_unrelated_bindings(self):
        items = [binding(name="billing", monitor="billing-metrics"),
                 binding(name="checkout", labels={"app": "checkout"}),
                 binding(name="search", monitor="search-metrics", namespace="other")]
        result = arbitrate.review(trace(frame(items)))
        self.assertEqual(result["decision"], "create_child")
        self.assertEqual(result["action"]["ownerGuard"]["name"], "checkout")


class Contention(unittest.TestCase):
    def test_two_claimants_conflict_with_no_action(self):
        result = arbitrate.review(trace(frame([binding(name="checkout-a", uid="u-a"),
                                               binding(name="checkout-b", uid="u-b")])))
        self.assertEqual(result["decision"], "conflict")
        self.assertNotIn("action", result)
        self.assertEqual([c["name"] for c in result["contenders"]], ["checkout-a", "checkout-b"])
        self.assertEqual(result["terminating"], [])

    def test_contenders_sorted_regardless_of_input_order(self):
        items = [binding(name="z", uid="u-z"), binding(name="a", uid="u-a"), binding(name="m", uid="u-m")]
        result = arbitrate.review(trace(frame(items)))
        self.assertEqual([c["name"] for c in result["contenders"]], ["a", "m", "z"])

    def test_conflict_even_when_monitor_already_owned_by_one(self):
        items = [binding(name="checkout-a", uid="u-a"), binding(name="checkout-b", uid="u-b")]
        child = monitor(owners=[owner_ref(name="checkout-a", uid="u-a")])
        result = arbitrate.review(trace(frame(items, state="found", child=child)))
        self.assertEqual(result["decision"], "conflict")

    def test_conflict_even_when_read_failed(self):
        items = [binding(name="checkout-a", uid="u-a"), binding(name="checkout-b", uid="u-b")]
        result = arbitrate.review(trace(frame(items, state="failed")))
        self.assertEqual(result["decision"], "conflict")

    def test_terminating_single_claimant_blocks(self):
        result = arbitrate.review(trace(frame([binding(deleting=True)])))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "owner_terminating")
        self.assertNotIn("action", result)

    def test_terminating_claimant_alongside_eligible_blocks(self):
        items = [binding(name="old", uid="u-old", deleting=True), binding(name="new", uid="u-new")]
        result = arbitrate.review(trace(frame(items)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "owner_terminating")
        self.assertEqual([c["name"] for c in result["claimants"]], ["new", "old"])
        self.assertNotIn("action", result)

    def test_two_eligible_plus_terminating_reports_conflict(self):
        items = [binding(name="a", uid="u-a"), binding(name="b", uid="u-b"),
                 binding(name="c", uid="u-c", deleting=True)]
        result = arbitrate.review(trace(frame(items)))
        self.assertEqual(result["decision"], "conflict")
        self.assertEqual([c["name"] for c in result["contenders"]], ["a", "b"])
        self.assertEqual([c["name"] for c in result["terminating"]], ["c"])


class ExistingMonitor(unittest.TestCase):
    def test_already_owned_is_idempotent(self):
        child = monitor(owners=[owner_ref()])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["decision"], "already_owned")
        self.assertNotIn("action", result)
        self.assertEqual(result["owner"], {"namespace": NS, "name": "checkout",
                                           "uid": "uid-checkout", "resourceVersion": "rv-1"})
        self.assertEqual(result["child"]["uid"], "mon-uid-1")

    def test_stale_owner_uid_blocks_recreated_binding(self):
        child = monitor(owners=[owner_ref(name="checkout", uid="uid-old-incarnation")])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "stale_owner_uid")
        self.assertEqual(result["owner"]["uid"], "uid-old-incarnation")

    def test_foreign_owner_blocks(self):
        child = monitor(owners=[owner_ref(name="other-binding", uid="uid-other")])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "foreign_owner")
        self.assertEqual(result["owner"]["name"], "other-binding")

    def test_unowned_child_is_not_adopted(self):
        result = arbitrate.review(trace(frame([binding()], state="found", child=monitor(owners=[]))))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "unowned_child")

    def test_missing_owner_references_key_is_unowned(self):
        result = arbitrate.review(trace(frame([binding()], state="found", child=monitor())))
        self.assertEqual(result["reason"], "unowned_child")

    def test_shared_ownership_blocks(self):
        child = monitor(owners=[owner_ref(), owner_ref(name="other", uid="uid-other")])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "shared_ownership")
        self.assertEqual(len(result["owners"]), 2)

    def test_non_controller_owner_blocks(self):
        child = monitor(owners=[owner_ref(controller=False)])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["reason"], "foreign_owner")
        self.assertIs(result["owner"]["controller"], False)

    def test_non_binding_owner_blocks(self):
        child = monitor(owners=[owner_ref(api="apps/v1", kind="Deployment")])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["reason"], "foreign_owner")

    def test_same_uid_under_other_name_is_ambiguous(self):
        child = monitor(owners=[owner_ref(name="legacy", uid="uid-checkout")])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "ambiguous_identity")

    def test_monitor_metadata_disagrees_with_read_target(self):
        child = monitor(name="someone-elses", owners=[owner_ref()])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "unexpected_child_key")

    def test_failed_read_with_single_claimant_is_inconclusive(self):
        result = arbitrate.review(trace(frame([binding()], state="failed")))
        self.assertEqual(result["decision"], "read_inconclusive")
        self.assertNotIn("action", result)


class NoClaimant(unittest.TestCase):
    def test_failed_read_without_claimant_is_inconclusive(self):
        self.assertEqual(arbitrate.review(trace(frame([], state="failed")))["decision"],
                         "read_inconclusive")

    def test_orphaned_monitor_points_at_absent_binding(self):
        child = monitor(owners=[owner_ref(name="deleted-binding", uid="uid-gone")])
        result = arbitrate.review(trace(frame([], state="found", child=child)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "orphaned_child")
        self.assertEqual(result["owner"]["uid"], "uid-gone")

    def test_monitor_owned_by_existing_non_claiming_binding_is_foreign(self):
        child = monitor(owners=[owner_ref(name="checkout", uid="uid-checkout")])
        other = binding(name="checkout", monitor="different-monitor")
        result = arbitrate.review(trace(frame([other], state="found", child=child)))
        self.assertEqual(result["reason"], "foreign_owner")

    def test_monitor_owned_by_previous_incarnation_of_existing_binding(self):
        child = monitor(owners=[owner_ref(name="checkout", uid="uid-old")])
        result = arbitrate.review(trace(frame([binding()], state="found", child=child)))
        # The recreated binding does not claim this monitor name, so the owner uid is stale.
        self.assertEqual(result["reason"], "stale_owner_uid")


class SnapshotIntegrity(unittest.TestCase):
    def test_incomplete_listing_blocks_even_with_single_claimant(self):
        result = arbitrate.review(trace(frame([binding()], complete=False)))
        self.assertEqual(result["decision"], "list_incomplete")
        self.assertNotIn("action", result)

    def test_incomplete_listing_blocks_conflict_verdict(self):
        items = [binding(name="a", uid="u-a"), binding(name="b", uid="u-b")]
        result = arbitrate.review(trace(frame(items, complete=False)))
        self.assertEqual(result["decision"], "list_incomplete")

    def test_two_versions_of_one_binding_are_ambiguous(self):
        items = [binding(version="rv-1"), binding(version="rv-2")]
        result = arbitrate.review(trace(frame(items)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "ambiguous_identity")

    def test_identical_duplicate_entries_are_tolerated(self):
        result = arbitrate.review(trace(frame([binding(), copy.deepcopy(binding())])))
        self.assertEqual(result["decision"], "create_child")

    def test_same_uid_under_two_names_is_ambiguous(self):
        items = [binding(name="a", uid="shared"), binding(name="b", uid="shared")]
        result = arbitrate.review(trace(frame(items)))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "ambiguous_identity")

    def test_read_target_must_match_frame_target(self):
        f = frame([binding()])
        f["monitorRead"]["target"] = {"namespace": NS, "name": "other"}
        result = arbitrate.review(trace(f))
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["reason"], "unexpected_read_target")


class WritePoint(unittest.TestCase):
    def test_matching_before_write_marks_write_point(self):
        first = frame([binding()])
        result = arbitrate.review(trace(first, before=copy.deepcopy(first)))
        self.assertEqual(result["decision"], "create_child")
        self.assertEqual(result["writePoint"], "matched_saved_observation")

    def test_new_claimant_makes_plan_stale(self):
        first = frame([binding()])
        second = frame([binding(), binding(name="rival", uid="uid-rival")])
        result = arbitrate.review(trace(first, before=second))
        self.assertEqual(result, {"decision": "plan_stale", "priorDecision": "create_child",
                                  "freshDecision": "conflict"})

    def test_disappearing_claimant_makes_plan_stale(self):
        first = frame([binding()])
        second = frame([], state="notFound")
        result = arbitrate.review(trace(first, before=second))
        self.assertEqual(result["decision"], "plan_stale")
        self.assertEqual(result["freshDecision"], "no_candidate")

    def test_monitor_appearing_with_foreign_owner_makes_plan_stale(self):
        first = frame([binding()])
        child = monitor(owners=[owner_ref(name="rival", uid="uid-rival")])
        second = frame([binding()], state="found", child=child)
        result = arbitrate.review(trace(first, before=second))
        self.assertEqual(result["decision"], "plan_stale")
        self.assertEqual(result["freshDecision"], "blocked")

    def test_changed_binding_version_makes_plan_stale(self):
        first = frame([binding(version="rv-1")])
        second = frame([binding(version="rv-2")])
        result = arbitrate.review(trace(first, before=second))
        self.assertEqual(result["decision"], "plan_stale")
        self.assertEqual(result["freshDecision"], "create_child")

    def test_changed_endpoint_makes_plan_stale(self):
        first = frame([binding()])
        second = frame([binding(endpoint={"path": "/other"})])
        result = arbitrate.review(trace(first, before=second))
        self.assertEqual(result["decision"], "plan_stale")

    def test_before_write_requires_an_initial_action(self):
        first = frame([], state="notFound")
        with self.assertRaises(ValueError):
            arbitrate.review(trace(first, before=copy.deepcopy(first)))
        first = frame([binding()], state="found", child=monitor(owners=[owner_ref()]))
        with self.assertRaises(ValueError):
            arbitrate.review(trace(first, before=copy.deepcopy(first)))


class Malformed(unittest.TestCase):
    def bad(self, mutate):
        f = frame([binding()])
        mutate(f)
        with self.assertRaises(ValueError):
            arbitrate.review(trace(f))

    def test_wrong_kind(self):
        self.bad(lambda f: f["bindings"]["items"][0].update(kind="ServiceMonitor"))

    def test_missing_spec_field(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"].pop("monitorName"))

    def test_extra_spec_field(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"].update(priority=1))

    def test_empty_match_labels(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"]["selector"].update(matchLabels={}))

    def test_non_string_match_label_value(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"]["selector"].update(matchLabels={"app": 1}))

    def test_unsupported_match_expressions(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"]["selector"].update(
            matchExpressions=[{"key": "app", "operator": "Exists"}]))

    def test_missing_port(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"].update(endpoint={"path": "/metrics"}))

    def test_unknown_endpoint_field(self):
        self.bad(lambda f: f["bindings"]["items"][0]["spec"]["endpoint"].update(port="web", scheme="https"))

    def test_missing_uid(self):
        self.bad(lambda f: f["bindings"]["items"][0]["metadata"].pop("uid"))

    def test_bad_deletion_timestamp(self):
        self.bad(lambda f: f["bindings"]["items"][0]["metadata"].update(deletionTimestamp="yesterday"))

    def test_naive_deletion_timestamp(self):
        self.bad(lambda f: f["bindings"]["items"][0]["metadata"].update(
            deletionTimestamp="2026-01-01T09:00:00"))

    def test_complete_must_be_boolean(self):
        self.bad(lambda f: f["bindings"].update(complete="yes"))

    def test_extra_frame_key(self):
        self.bad(lambda f: f.update(extra=1))

    def test_monitor_wrong_api_version(self):
        self.bad(lambda f: f["monitorRead"].update(
            state="found", object={**monitor(), "apiVersion": "v1"}))

    def test_monitor_owner_references_must_be_array(self):
        self.bad(lambda f: f["monitorRead"].update(
            state="found", object=monitor(owners={"name": "x"})))

    def test_not_found_with_object(self):
        self.bad(lambda f: f["monitorRead"].update(object=monitor()))

    def test_frame_not_object(self):
        with self.assertRaises(ValueError):
            arbitrate.review(trace([]))


class CommandLine(unittest.TestCase):
    def test_examples_exit_codes(self):
        expected = {"create-plan.json": (0, "create_child"),
                    "conflict.json": (1, "conflict"),
                    "already-owned.json": (0, "already_owned")}
        for name, (code, decision) in expected.items():
            proc = run_cli(json.loads((ROOT / "examples" / name).read_text(encoding="utf-8")))
            self.assertEqual(proc.returncode, code, name)
            self.assertEqual(json.loads(proc.stdout)["decision"], decision, name)
            self.assertEqual(proc.stderr, b"", name)

    def test_stdout_is_lf_only_utf8(self):
        proc = run_cli(json.loads((ROOT / "examples" / "create-plan.json").read_text(encoding="utf-8")),
                       stdin=True)
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn(b"\r", proc.stdout)
        self.assertTrue(proc.stdout.endswith(b"}\n"))

    def test_malformed_file_exits_two(self):
        proc = run_cli({"observed": {"target": {}}})
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"Invalid trace", proc.stderr)

    def test_duplicate_json_key_exits_two(self):
        raw = b'{"observed": {"a": 1, "a": 2}}'
        proc = subprocess.run([sys.executable, str(ROOT / "arbitrate.py"), "-"],
                              input=raw, capture_output=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"duplicate JSON key", proc.stderr)

    def test_nonfinite_json_exits_two(self):
        raw = b'{"observed": NaN}'
        proc = subprocess.run([sys.executable, str(ROOT / "arbitrate.py"), "-"],
                              input=raw, capture_output=True)
        self.assertEqual(proc.returncode, 2)

    def test_missing_file_exits_two(self):
        proc = subprocess.run([sys.executable, str(ROOT / "arbitrate.py"),
                               str(ROOT / "examples" / "does-not-exist.json")],
                              capture_output=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"Invalid trace", proc.stderr)


class ExhaustiveSweep(unittest.TestCase):
    """Every claimant/ownership combination keeps the one-action invariant."""

    def test_action_only_with_exactly_one_eligible_claimant(self):
        names = ["a", "b", "c"]
        checked = 0
        for mask in range(1 << len(names)):
            for deleting_mask in range(1 << len(names)):
                items, eligible = [], []
                for i, name in enumerate(names):
                    if mask & (1 << i):
                        deleting = bool(deleting_mask & (1 << i))
                        items.append(binding(name=name, uid=f"u-{name}", deleting=deleting))
                        if not deleting:
                            eligible.append({"name": name, "uid": f"u-{name}"})
                for state in ("notFound", "failed", "found-owned", "found-unowned"):
                    if state == "notFound":
                        f = frame(items, state="notFound")
                    elif state == "failed":
                        f = frame(items, state="failed")
                    elif state == "found-owned":
                        owners = [owner_ref(name=eligible[0]["name"], uid=eligible[0]["uid"])] if eligible else []
                        f = frame(items, state="found", child=monitor(owners=owners))
                    else:
                        f = frame(items, state="found", child=monitor(owners=[]))
                    result = arbitrate.review(trace(f))
                    has_action = "action" in result
                    if has_action:
                        self.assertEqual(result["decision"], "create_child")
                        self.assertEqual(len(eligible), 1)
                        self.assertEqual(state, "notFound")
                        self.assertEqual(result["action"]["ownerGuard"]["name"], eligible[0]["name"])
                    if result["decision"] in ("create_child", "already_owned", "no_candidate"):
                        self.assertIn(result["decision"], arbitrate.READY)
                    checked += 1
        self.assertEqual(checked, 8 * 8 * 4)

    def test_create_plan_round_trips_to_already_owned(self):
        """A monitor built from the create action reads back as already_owned."""
        first = arbitrate.review(trace(frame([binding()])))
        created = copy.deepcopy(first["action"]["object"])
        created["metadata"]["uid"] = "mon-uid-new"
        created["metadata"]["resourceVersion"] = "rv-m2"
        result = arbitrate.review(trace(frame([binding()], state="found", child=created)))
        self.assertEqual(result["decision"], "already_owned")


if __name__ == "__main__":
    unittest.main()
