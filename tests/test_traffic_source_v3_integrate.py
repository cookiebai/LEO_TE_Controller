#!/usr/bin/env python3
"""Unit tests for V3 TCP/UDP per-flow protocol support on the 66-sat controller."""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

CONTROLLER_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "traffic_source_v3"
ORIG_EXT12_PATH = FIXTURES / "demands_ext12.json"
V3_JSON_PATH = FIXTURES / "demands_ext12_v3_tcp.json"

sys.path.insert(0, str(CONTROLLER_ROOT))
from integration.benchmark_workflow_integrate import (  # noqa: E402
    prepare_demands, resolve_endpoint_identity, up_satellite_neighbors,
)
import integration.manual_integrate as manual_integrate  # noqa: E402
import integration.node_ops_integrate as node_ops  # noqa: E402

_agent_spec = importlib.util.spec_from_file_location(
    "leo_throughput_agent",
    CONTROLLER_ROOT / "throughput" / "bin" / "leo_throughput_agent.py",
)
agent_mod = importlib.util.module_from_spec(_agent_spec)
_agent_spec.loader.exec_module(agent_mod)

_iperf_spec = importlib.util.spec_from_file_location(
    "iperf3_wrap",
    CONTROLLER_ROOT / "throughput" / "bin" / "iperf3_wrap.py",
)
iperf_wrap = importlib.util.module_from_spec(_iperf_spec)
_iperf_spec.loader.exec_module(iperf_wrap)

_redis_source_spec = importlib.util.spec_from_file_location(
    "leo_redis_source",
    CONTROLLER_ROOT / "throughput" / "lib" / "leo_throughput" / "redis_source.py",
)
redis_source_mod = importlib.util.module_from_spec(_redis_source_spec)
_redis_source_spec.loader.exec_module(redis_source_mod)

_validate_plan2_spec = importlib.util.spec_from_file_location(
    "validate_plan2_split",
    CONTROLLER_ROOT / "deployment" / "validation" / "validate_plan2_split.py",
)
validate_plan2_split = importlib.util.module_from_spec(_validate_plan2_spec)
_validate_plan2_spec.loader.exec_module(validate_plan2_split)


def make_66sat_addresses():
    return {
        f"L{ring:02d}{node:02d}": f"fc00:{ring}:{node}::1"
        for ring in range(1, 7)
        for node in range(1, 12)
    }


def make_agent_args(transport_mode="mixed", node="L0101"):
    return types.SimpleNamespace(
        node=node,
        family="ipv6",
        native=False,
        transport_mode=transport_mode,
        port_base=5201,
        source_port_base=42001,
        destination_address_type="loopback",
        payload_bytes=1200,
    )


class TestV3TcpProtocolSupport(unittest.TestCase):
    def setUp(self):
        self.addresses = make_66sat_addresses()
        self.classes = {"class_1_urllc", "class_2_embb", "class_3_background"}
        self.orig_demands = json.loads(ORIG_EXT12_PATH.read_text(encoding="utf-8"))
        self.v3_demands = json.loads(V3_JSON_PATH.read_text(encoding="utf-8"))

    def test_v3_json_alignment_and_counts(self):
        self.assertEqual(len(self.v3_demands), 24)
        self.assertEqual(sum(d["demand"] for d in self.v3_demands), 95000)
        base_keys = ("id", "src", "dst", "class", "demand", "tx_node", "tx_ip")
        for orig, v3 in zip(self.orig_demands, self.v3_demands):
            for k in base_keys:
                self.assertEqual(orig[k], v3[k], f"Mismatch on {orig['id']}.{k}")
            self.assertIn(v3["protocol"], ("tcp", "udp"))
            self.assertTrue(v3["scenario"])
            self.assertTrue(v3["business_type"])

        tcp_flows = [d for d in self.v3_demands if d["protocol"] == "tcp"]
        udp_flows = [d for d in self.v3_demands if d["protocol"] == "udp"]
        self.assertEqual(len(tcp_flows), 11)
        self.assertEqual(len(udp_flows), 13)
        self.assertEqual(sum(d["demand"] for d in tcp_flows), 53100)
        self.assertEqual(sum(d["demand"] for d in udp_flows), 41900)

    def test_prepare_demands_preserves_protocol_and_metadata(self):
        accepted, skipped = prepare_demands(self.v3_demands, self.addresses, self.classes)
        self.assertEqual(skipped, [])
        self.assertEqual(len(accepted), 24)
        for src_item, acc_item in zip(self.v3_demands, accepted):
            self.assertEqual(acc_item["protocol"], src_item["protocol"])
            self.assertEqual(acc_item["scenario"], src_item["scenario"])
            self.assertEqual(acc_item["business_type"], src_item["business_type"])

    def test_prepare_demands_normalizes_and_rejects_invalid_protocol(self):
        sample = [
            dict(self.orig_demands[0], protocol="TCP"),
            dict(self.orig_demands[1], protocol="sctp"),
            dict(self.orig_demands[2]),  # legacy: no protocol
        ]
        accepted, skipped = prepare_demands(sample, self.addresses, self.classes)
        self.assertEqual(len(accepted), 2)
        self.assertEqual(accepted[0]["protocol"], "tcp")
        self.assertNotIn("protocol", accepted[1])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["id"], self.orig_demands[1]["id"])
        self.assertIn("protocol", skipped[0]["reason"])

    def test_agent_validate_demands_protocol(self):
        agent_mod.validate_demands(self.v3_demands)
        agent_mod.validate_demands(self.orig_demands)
        bad = [dict(self.orig_demands[0], protocol="quic")]
        with self.assertRaises(agent_mod.AgentError):
            agent_mod.validate_demands(bad)

    def test_agent_prepare_flows_mixed_uses_per_flow_protocol(self):
        node_map = {n: {"loopback_ipv6": ip} for n, ip in self.addresses.items()}
        flows = agent_mod.prepare_flows(self.v3_demands, make_agent_args("mixed"), node_map)
        self.assertEqual(len(flows), 24)
        for src_item, flow in zip(self.v3_demands, flows):
            self.assertEqual(flow["transport"], src_item["protocol"])

    def test_agent_prepare_flows_mixed_fallback_for_legacy_json(self):
        node_map = {n: {"loopback_ipv6": ip} for n, ip in self.addresses.items()}
        flows = agent_mod.prepare_flows(self.orig_demands, make_agent_args("mixed"), node_map)
        expected = ["udp" if i % 2 == 0 else "tcp" for i in range(len(flows))]
        self.assertEqual([f["transport"] for f in flows], expected)

    def test_agent_cli_flags_override_per_flow_protocol(self):
        node_map = {n: {"loopback_ipv6": ip} for n, ip in self.addresses.items()}
        udp_flows = agent_mod.prepare_flows(self.v3_demands, make_agent_args("udp"), node_map)
        self.assertTrue(all(f["transport"] == "udp" for f in udp_flows))
        tcp_flows = agent_mod.prepare_flows(self.v3_demands, make_agent_args("tcp"), node_map)
        self.assertTrue(all(f["transport"] == "tcp" for f in tcp_flows))

    def capture_iperf_client_command(self, transport, extra_argv=()):
        protocol = transport.upper()
        raw = {
            "start": {
                "timestamp": {"timesecs": 1798111506},
                "test_start": {"protocol": protocol},
                "connected": [{"remote_host": "fc00:5:6::1"}],
                "target_bitrate": 4400000,
            },
            "intervals": [{
                "streams": [{"sender": True}],
                "sum": {"start": 0, "end": 1, "seconds": 1, "bytes": 1000, "bits_per_second": 8000},
            }],
            "end": {},
        }
        argv = [
            "client", "--destination", "fc00:5:6::1", "--transport", transport,
            "--port", "5201", "--rate-mbps", "4.4", "--duration", "1",
            "--family", "ipv6", "--output", "/tmp/iperf-normalized.json",
            *extra_argv,
        ]
        args = iperf_wrap.parse_args(argv)
        completed = types.SimpleNamespace(returncode=0, stdout=json.dumps(raw), stderr="")
        with unittest.mock.patch.object(iperf_wrap, "wait_until"), \
             unittest.mock.patch.object(iperf_wrap, "write_normalized"), \
             unittest.mock.patch.object(iperf_wrap.subprocess, "run", return_value=completed) as run_mock:
            iperf_wrap.run_client(args)
        return run_mock.call_args.args[0]

    def test_iperf_client_tcp_passes_default_srv6_safe_mss_and_fq_rate(self):
        cmd = self.capture_iperf_client_command("tcp")
        self.assertIn("-M", cmd)
        self.assertEqual(cmd[cmd.index("-M") + 1], "1200")
        self.assertIn("--fq-rate", cmd)
        self.assertEqual(cmd[cmd.index("--fq-rate") + 1], "4400000")
        self.assertNotIn("-b", cmd)

    def test_iperf_client_tcp_legacy_bitrate_override(self):
        cmd = self.capture_iperf_client_command("tcp", ["--tcp-rate-mode", "bitrate"])
        self.assertIn("-b", cmd)
        self.assertEqual(cmd[cmd.index("-b") + 1], "4400000")
        self.assertNotIn("--fq-rate", cmd)
        self.assertIn("-M", cmd)

    def test_iperf_client_tcp_mss_override_and_udp_compatibility(self):
        tcp_cmd = self.capture_iperf_client_command("tcp", ["--tcp-mss-bytes", "1100"])
        self.assertEqual(tcp_cmd[tcp_cmd.index("-M") + 1], "1100")
        udp_cmd = self.capture_iperf_client_command("udp")
        self.assertNotIn("-M", udp_cmd)
        self.assertNotIn("--fq-rate", udp_cmd)
        self.assertIn("-u", udp_cmd)
        self.assertIn("-b", udp_cmd)
        self.assertEqual(udp_cmd[udp_cmd.index("-b") + 1], "4400000")

    def test_solver_as_of_controls_queue_snapshot_freshness(self):
        from integration.lyapunov_solver_integrate import fuse
        settings = {
            "defaults": {"capacity_mbps": 16, "delay_ms": 10, "loss_rate": 0},
            "loss_penalty_ms": 0,
            "drop_penalty_bytes": 1500,
            "queue": {"max_age_seconds": 5},
            "telemetry": {"max_age_seconds": 60},
        }
        topology = {
            "nodes": [{"id": "L0101"}, {"id": "L0102"}],
            "links": [{"src": "L0101", "dst": "L0102", "igp_metric": 10}],
        }
        queues = {"L0101": {"node": "L0101", "timestamp": 1000.0, "links": [
            {"src": "L0101", "dst": "L0102", "measured": True, "carrier": "up", "queue_bytes": 1234}
        ]}}
        _, fresh_audit = fuse(topology, {"links": []}, queues, settings, now=1000.0)
        _, stale_audit = fuse(topology, {"links": []}, queues, settings, now=1010.0)
        self.assertEqual(fresh_audit[0]["queue_bytes"], 1234)
        self.assertEqual(stale_audit[0]["queue_bytes"], 0.0)
        self.assertIn("queue_bytes", stale_audit[0]["fallbacks"])

    def test_manual_post_exit_solve_requires_captured_queue_evidence(self):
        source = (CONTROLLER_ROOT / "integration" / "manual_integrate.py").read_text(encoding="utf-8")
        self.assertIn("--post-exit", source)
        self.assertIn("--queues-file", source)
        self.assertIn("--as-of", source)
        self.assertIn("Post-exit solve requested before the traffic end time", source)
        self.assertIn("Post-exit solve requires --queues-file and --as-of", source)
        self.assertIn("post_exit=a.post_exit", source)

    def test_post_exit_publish_extends_expiry_only_when_explicit(self):
        from integration.policy_apply_integrate import request_expiry
        self.assertEqual(request_expiry(100.0, 90.0, timeout=15, post_exit=False), 100.0)
        self.assertEqual(request_expiry(200.0, 90.0, timeout=15, post_exit=False), 105.0)
        self.assertEqual(request_expiry(100.0, 110.0, timeout=15, post_exit=True), 125.0)

    def test_control_redis_tcp_connect_applies_srv6_safe_mss(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        try:
            client = redis_source_mod.tcp_connect("127.0.0.1", server.getsockname()[1], timeout=2)
            try:
                self.assertLessEqual(client.getsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG), 1200)
            finally:
                client.close()
        finally:
            server.close()
        self.assertEqual(redis_source_mod.CONTROL_TCP_MAXSEG, 1200)


class TestManualPrepareNodeInference(unittest.TestCase):
    def neighbor_output(self, *peers):
        rows = "\n".join(
            f"  {peer:<20}eth0        1  Up           28       0000.0000.0000"
            for peer in peers
        )
        return "Area SRv6:\n  System Id           Interface   L  State        Holdtime SNPA\n" + rows + "\n"

    def resolve(self, **kwargs):
        options = dict(identities=set(), neighbor_text="", status_file="/tmp/definitely-missing-traffic-status.json", environ={})
        options.update(kwargs)
        return resolve_endpoint_identity(**options)

    def test_satellite_node_without_node_still_uses_satellite_identity(self):
        self.assertEqual(
            self.resolve(identities={"L0101"}, neighbor_text=self.neighbor_output("L0306")),
            "L0101",
        )

    def test_isis_hostname_neighbor_infers_src_satellite_name(self):
        text = self.neighbor_output("L0306")
        self.assertEqual(up_satellite_neighbors(text), ["L0306"])
        self.assertEqual(self.resolve(neighbor_text=text), "SRC_L0306")

    def test_isis_system_id_neighbor_infers_src_satellite_name(self):
        text = self.neighbor_output("0000.0003.0006")
        self.assertEqual(up_satellite_neighbors(text), ["L0306"])
        self.assertEqual(self.resolve(neighbor_text=text), "SRC_L0306")

    def test_non_unique_or_missing_neighbor_falls_back_to_status_json_then_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "status.json"
            status.write_text(json.dumps({"node": "SRC_L0306"}), encoding="utf-8")
            self.assertEqual(self.resolve(neighbor_text="", status_file=status), "SRC_L0306")
            self.assertEqual(
                self.resolve(neighbor_text=self.neighbor_output("L0306", "L0307"), status_file=status),
                "SRC_L0306",
            )
        missing = "/tmp/definitely-missing-traffic-status.json"
        self.assertEqual(
            self.resolve(status_file=missing, environ={"TRAFFIC_NODE_NAME": "SRC_L0306", "NODE_NAME": "IGNORED"}),
            "SRC_L0306",
        )
        self.assertEqual(
            self.resolve(status_file=missing, environ={"NODE_NAME": "SRC_L0307"}),
            "SRC_L0307",
        )

    def test_explicit_node_overrides_satellite_isis_status_and_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "status.json"
            status.write_text(json.dumps({"node": "STATUS_NAME"}), encoding="utf-8")
            self.assertEqual(
                resolve_endpoint_identity(
                    "EXPLICIT_SRC",
                    identities={"L0101"},
                    neighbor_text=self.neighbor_output("L0306"),
                    status_file=status,
                    environ={"TRAFFIC_NODE_NAME": "ENV_NAME", "NODE_NAME": "NODE_ENV"},
                ),
                "EXPLICIT_SRC",
            )

    def test_no_legal_non_satellite_identity_is_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, "--node.*IS-IS"):
            self.resolve(environ={"TRAFFIC_NODE_NAME": "L0306", "NODE_NAME": "invalid name"})
        with self.assertRaisesRegex(ValueError, "--node.*IS-IS"):
            self.resolve()

    def test_manual_prepare_passes_inferred_identity_to_preparation(self):
        client = unittest.mock.Mock()
        client.get.side_effect = ["manual-test-run", "task1", None]
        context = unittest.mock.MagicMock()
        context.__enter__.return_value = client
        with tempfile.TemporaryDirectory() as directory, \
                unittest.mock.patch.dict(os.environ, {}, clear=False), \
                unittest.mock.patch("integration.manual_integrate.connection", return_value=context), \
                unittest.mock.patch("integration.manual_integrate.local_addresses", return_value=set()), \
                unittest.mock.patch("integration.manual_integrate.RUNTIME", Path(directory)), \
                unittest.mock.patch("integration.manual_integrate.resolve_endpoint_identity", return_value="SRC_L0306") as resolve, \
                unittest.mock.patch("integration.manual_integrate.prepare", return_value={"status": "WORKER_LAUNCHED", "run_id": "manual-test-run"}) as prepare, \
                unittest.mock.patch("integration.manual_integrate.write_json"):
            report = manual_integrate.prepare_node("fc00:100:63::2", 30)
        self.assertEqual(report["status"], "WORKER_LAUNCHED")
        resolve.assert_called_once_with(None)
        self.assertEqual(prepare.call_args.kwargs["node_override"], "SRC_L0306")


class TestGroundSenderCompatibility(unittest.TestCase):
    def test_explicit_sender_keeps_socket_address(self):
        from integration.policy_apply_integrate import controller_endpoint
        plan = dict(controller_node=None, controller_address="fd01::1", controller_sender="GROUND_CTRL")
        self.assertEqual(controller_endpoint(plan), ("GROUND_CTRL", "fd01::1"))

    def test_invalid_sender_is_rejected(self):
        from integration.policy_apply_integrate import controller_endpoint
        for name in ("", "L0101", "invalid name", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                controller_endpoint(dict(controller_node=None, controller_address="fd01::1", controller_sender=name))

    def test_queue_agent_excludes_eth0_feeder_and_eth5_traffic_source(self):
        from integration.queue_agent_integrate import configured_ports, neighbor_ports
        frr_conf = "\n".join([
            "interface lo",
            " ipv6 router isis SRv6",
            "interface eth0",
            " ipv6 router isis SRv6",
            "interface eth1",
            " ipv6 router isis SRv6",
            "interface eth2",
            " ipv6 router isis SRv6",
            "interface eth5",
            " ipv6 router isis SRv6",
        ])
        self.assertEqual(configured_ports(frr_conf), ["eth1", "eth2"])
        topology = {
            "local_node": "L0101",
            "area": "SRv6",
            "level": 1,
            "nodes": [
                {"id": "L0101", "system_id": "0000.0001.0001", "hostnames": ["L0101"]},
                {"id": "L0102", "system_id": "0000.0001.0002", "hostnames": ["L0102"]},
            ],
            "ignored_leaf_system_ids": ["0000.00c8.0005"],
        }
        neigh = "\n".join([
            "Area SRv6:",
            "  System Id           Interface   L  State        Holdtime SNPA",
            "  GROUND_CTRL         eth0        1  Up           8        0000.0000.0000",
            "  L0102               eth1        1  Up           8        0000.0000.0000",
            "  SRC_L0101           eth5        1  Up           8        0000.0000.0000",
        ])
        issues = []
        local, ports = neighbor_ports(topology, neigh, issues=issues)
        self.assertEqual(local, "L0101")
        self.assertEqual(ports, {"eth1": "L0102"})
        self.assertEqual(issues, [])


    def test_route_monitor_accepts_ground_ctrl_and_legacy_ipv6_sender(self):
        from integration.policy_apply_integrate import controller_endpoint
        script_path = Path(__file__).resolve().parents[1] / "deployment" / "integration" / "route_monitor.sh"
        script_text = script_path.read_text(encoding="utf-8")
        py_start = script_text.index("<<'PY'\n") + len("<<'PY'\n")
        py_end = script_text.index("\ndef adjacent(")
        snippet = script_text[py_start:py_end]
        ns = {}
        from unittest import mock as _mock
        with _mock.patch.object(sys, "argv", ["route_monitor.sh", "L0101", "fc00:1:1::1", "6504"]):
            exec(compile(snippet, str(script_path), "exec"), ns)
        allowed = ns["ground_source_allowed"]

        # 1) Explicit GROUND_CTRL from sender policy_apply_integrate -> route_monitor
        sender_gc, addr_gc = controller_endpoint(
            dict(controller_node=None, controller_address="fc00:100:63::2", controller_sender="GROUND_CTRL")
        )
        self.assertTrue(allowed(sender_gc, addr_gc))

        # 2) Legacy ground controller using its IPv6 address as sender -> route_monitor
        sender_legacy, addr_legacy = controller_endpoint(
            dict(controller_node=None, controller_address="fc00:100:63::2")
        )
        self.assertEqual(sender_legacy, "fc00:100:63::2")
        self.assertTrue(allowed(sender_legacy, addr_legacy))

        # 3) Spoofed IPv6 sender or non-whitelisted source must be rejected
        self.assertFalse(allowed("fc00:100:63::3", "fc00:100:63::2"))
        self.assertFalse(allowed("fc00:200:1::1", "fc00:200:1::1"))
        self.assertFalse(allowed("GROUND_CTRL", "fc00:200:1::1"))
        self.assertFalse(allowed("OTHER_CTRL", "fc00:100:63::2"))


class TestNodeOpsIntegrate(unittest.TestCase):
    @staticmethod
    def completed(stdout="", returncode=0, stderr=""):
        return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)

    def make_ip_runner(self, main_lines, table_6004_lines, delete_calls):
        def runner(argv, timeout=10):
            if argv[:4] == ["ip", "-6", "route", "show"]:
                if "table" in argv:
                    self.assertEqual(argv[argv.index("table") + 1], "6004")
                    return self.completed("\n".join(table_6004_lines) + ("\n" if table_6004_lines else ""))
                return self.completed("\n".join(main_lines) + ("\n" if main_lines else ""))
            if argv[:4] == ["ip", "-6", "route", "del"]:
                delete_calls.append(list(argv))
                return self.completed()
            raise AssertionError(f"unexpected command: {argv}")
        return runner

    def test_clear_srv6_deletes_only_exact_encap_seg6_routes(self):
        main_lines = [
            "fc00:0002:0002::1  encap seg6 mode encap segs 2 [ fc00:0001:0002::1 fc00:0002:0002::1 ] dev eth1 metric 1024 pref medium",
            "fc00:0001:0001::/48 encap seg6local action End dev lo metric 1024 pref medium",
            "fc00:100::/64 dev eth0 proto kernel metric 256 pref medium",
            "fc00:0002:0002::1 via fe80::1 dev eth1 proto isis metric 20 pref medium",
            "fe80::/64 dev eth0 proto kernel metric 256 pref medium",
        ]
        table_lines = [
            "fc00:0003:0003::1 encap seg6 mode encap segs 1 [ fc00:0001:0003::1 ] dev eth2 metric 10 pref medium",
            "fc00:200::/64 dev eth3 proto kernel metric 256 pref medium",
        ]
        delete_calls = []
        payload, rc = node_ops.clear_srv6(runner=self.make_ip_runner(main_lines, table_lines, delete_calls))

        self.assertEqual(rc, 0)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["removed_main"], 1)
        self.assertEqual(payload["removed_table_6004"], 1)
        self.assertEqual(len(delete_calls), 2)
        deleted_prefixes = [call[4] for call in delete_calls]
        self.assertIn("fc00:0002:0002::1", deleted_prefixes)
        self.assertIn("fc00:0003:0003::1", deleted_prefixes)
        self.assertNotIn("fc00:0001:0001::/48", deleted_prefixes)
        self.assertNotIn("fc00:100::/64", deleted_prefixes)

        main_delete = next(call for call in delete_calls if call[4] == "fc00:0002:0002::1")
        segs_index = main_delete.index("segs") + 1
        self.assertEqual(main_delete[segs_index], "fc00:0001:0002::1,fc00:0002:0002::1")
        self.assertNotIn("[", main_delete)
        self.assertNotIn("pref", main_delete)
        table_delete = next(call for call in delete_calls if call[4] == "fc00:0003:0003::1")
        self.assertEqual(table_delete[5:7], ["table", "6004"])

    def test_clear_srv6_is_idempotent_when_no_encap_seg6_routes_exist(self):
        ordinary_lines = [
            "fc00:0001:0001::/48 encap seg6local action End dev lo metric 1024 pref medium",
            "fc00:100::/64 dev eth0 proto kernel metric 256 pref medium",
            "default via fe80::1 dev eth0 proto ra metric 100 pref medium",
        ]
        delete_calls = []
        payload, rc = node_ops.clear_srv6(runner=self.make_ip_runner(ordinary_lines, ordinary_lines, delete_calls))
        self.assertEqual(rc, 0)
        self.assertEqual(payload, {"status": "ok", "removed_main": 0, "removed_table_6004": 0})
        self.assertEqual(delete_calls, [])

    @staticmethod
    def write_fake_cmdline(root, pid, *argv):
        process_dir = Path(root) / str(pid)
        process_dir.mkdir(parents=True, exist_ok=True)
        (process_dir / "cmdline").write_bytes(b"\0".join(item.encode() for item in argv) + b"\0")

    def populate_monitor_proc(self, root):
        self.write_fake_cmdline(root, 101, "bash", "/route_monitor.sh")
        self.write_fake_cmdline(root, 102, "python3", "-", "L0101", "fc00:0001:0001::1", "6504")
        self.write_fake_cmdline(root, 103, "python3", "-", "L0101", "fc00:0001:0001::1", "6505")
        self.write_fake_cmdline(root, 104, "python3", "-c", "print('unrelated')")
        self.write_fake_cmdline(root, 105, "sh", "-c", "sh /route_monitor.sh")
        self.write_fake_cmdline(root, os.getpid(), "python3", "-", "L0101", "fc00:0001:0001::1", "6504")

    @staticmethod
    def write_fake_udp6_listener(root, inode=12345, port_hex="1968"):
        net_dir = Path(root) / "net"
        net_dir.mkdir(parents=True, exist_ok=True)
        (net_dir / "udp6").write_text(
            "  sl  local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode ref pointer drops\n"
            f"  0: {'0' * 32}:{port_hex} {'0' * 32}:0000 07 00000000:00000000 00:00000000 00000000 0 0 {inode} 2 0000000000000000 0\n",
            encoding="utf-8",
        )

    @staticmethod
    def give_udp_socket(root, pid, inode=12345):
        fd = Path(root) / str(pid) / "fd"
        fd.mkdir(exist_ok=True)
        (fd / str(inode)).symlink_to(f"socket:[{inode}]")

    def test_monitor_occupied_when_socket_owner_cannot_be_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate_monitor_proc(root)
            self.write_fake_udp6_listener(root)
            self.assertEqual(node_ops.monitor_status(root)["status"], "occupied")
            self.give_udp_socket(root, 104)
            status = node_ops.monitor_status(root)
            self.assertEqual(status["status"], "occupied")
            self.assertEqual(status["socket_pids"], [104])
            self.assertEqual(status["monitor_pids"], [101, 102])
            launch = unittest.mock.Mock()
            reply, rc = node_ops.start_monitor(proc_root=root, popen_factory=launch)
            self.assertNotEqual(rc, 0)
            self.assertFalse(reply["started"])
            launch.assert_not_called()

    def test_monitor_rejects_unrelated_listener_even_with_listen_log(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_fake_cmdline(root, 104, "python3", "other.py")
            self.write_fake_udp6_listener(root)
            self.give_udp_socket(root, 104)
            log = root / "receiver.log"
            log.write_text("LISTEN port=6504\n")
            self.assertEqual(node_ops.monitor_status(root)["status"], "occupied")
            self.assertFalse(node_ops.wait_for_monitor_ready(log, 0, 0, proc_root=root))
            payload, rc = node_ops.stop_monitor(proc_root=root, killer=self.fail)
            self.assertNotEqual(rc, 0)
            self.assertEqual(payload["signaled"], [])

    def test_monitor_detects_second_occupied_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate_monitor_proc(root)
            self.write_fake_udp6_listener(root)
            self.give_udp_socket(root, 102)
            other = (root / "net" / "udp6").read_text().replace("12345", "67890")
            (root / "net" / "udp").write_text(other)
            self.give_udp_socket(root, 104, 67890)
            self.assertEqual(node_ops.monitor_status(root)["status"], "occupied")
            (root / "net" / "udp").unlink()
            self.assertEqual(node_ops.monitor_status(root)["status"], "running")
            (root / "net" / "udp6").unlink()
            self.assertEqual(node_ops.monitor_status(root)["status"], "stopped")

    def test_monitor_process_matching_is_precise_and_excludes_current_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate_monitor_proc(root)
            self.write_fake_udp6_listener(root)
            self.give_udp_socket(root, 102)
            rows = node_ops.scan_monitor_processes(proc_root=root)
            self.assertEqual([row["pid"] for row in rows], [101, 102])
            self.assertEqual([row["kind"] for row in rows], ["shell", "python"])

            status = node_ops.monitor_status(proc_root=root)
            self.assertEqual(status["status"], "running")
            self.assertEqual(status["monitor_pids"], [101, 102])
            self.assertNotIn(os.getpid(), status["pids"])
            self.assertNotIn(103, status["pids"])
            self.assertNotIn(104, status["pids"])
            self.assertNotIn(105, status["pids"])

    def test_monitor_stop_signals_only_exact_route_monitor_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.populate_monitor_proc(root)
            kill_calls = []

            def fake_kill(pid, sig):
                kill_calls.append((pid, sig))
                shutil.rmtree(root / str(pid), ignore_errors=True)

            payload, rc = node_ops.stop_monitor(
                timeout=0.5,
                proc_root=root,
                killer=fake_kill,
                sleeper=lambda _seconds: None,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["signaled"], [101, 102])
            self.assertEqual(kill_calls, [(101, signal.SIGTERM), (102, signal.SIGTERM)])
            self.assertTrue((root / "103").exists())
            self.assertTrue((root / "104").exists())
            self.assertTrue((root / "105").exists())
            self.assertTrue((root / str(os.getpid())).exists())

    def test_monitor_stop_is_idempotent_and_does_not_touch_unrelated_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_fake_cmdline(root, 201, "python3", "-c", "print('unrelated')")
            kill_calls = []
            payload, rc = node_ops.stop_monitor(
                timeout=0.2,
                proc_root=root,
                killer=lambda pid, sig: kill_calls.append((pid, sig)),
                sleeper=lambda _seconds: None,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "ok")
            self.assertTrue(payload["already_stopped"])
            self.assertEqual(payload["signaled"], [])
            self.assertEqual(kill_calls, [])

    def test_route_monitor_local_end_route_install_is_restart_safe(self):
        script = (CONTROLLER_ROOT / "deployment" / "integration" / "route_monitor.sh").read_text(encoding="utf-8")
        self.assertIn('end_route=(ip -6 route replace "$LOCATOR_PREFIX" encap seg6local action End dev lo)', script)

    def test_run_integrate_help_includes_node_ops_commands(self):
        result = subprocess.run(
            ["sh", str(CONTROLLER_ROOT / "run_integrate.sh"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("clear-srv6", result.stdout)
        self.assertIn("monitor", result.stdout)


class TestPlan2SplitValidation(unittest.TestCase):
    def write_evidence(self, root, solver_delta=0.0, include_solver_asof=True, capture_offset=0.5):
        capture_at = 1000.0
        solver_asof = capture_at + solver_delta if include_solver_asof else None
        flow_ids = [f"biz{i:03d}" for i in range(24)]
        flows = {flow_id: {} for flow_id in flow_ids}
        routes = {flow_id: [] for flow_id in flow_ids}
        queue_nodes = [
            f"L{ring:02d}{node:02d}"
            for ring in range(1, 7)
            for node in range(1, 12)
        ]
        queues = {
            node: {
                "node": node,
                "timestamp": capture_at,
                "links": [{
                    "src": node,
                    "dst": "peer",
                    "measured": True,
                    "carrier": "up",
                    "queue_bytes": 100.0 if index == 0 else 0.0,
                }],
            }
            for index, node in enumerate(queue_nodes)
        }
        core_flows = {
            flow_id: {"configured_mbps": 10.0, "te_rx_mbps": 10.0}
            for flow_id in ("biz020", "biz021", "biz022", "biz023", "biz024")
        }
        solve = {
            "status": "PLAN_READY",
            "routes": 24,
            "post_exit": True,
            "solver_input_as_of": solver_asof,
            "queues_file": "/run/leo-te/result/baseline-queues.json",
        }
        payloads = {
            "analysis-mixed.json": {
                "strict_rate_acceptance": {
                    "network_within_95_5_mbps": True,
                    "tcp_all_nonzero": True,
                    "tcp_all_within_configured_plus_2pct_mean": True,
                },
                "core_flows": core_flows,
            },
            "comparison.json": {"valid": True, "checks": {}},
            "baseline.json": {"flows": flows, "receive_coverage": {"status": "complete"}, "run_id": "baseline-run"},
            "te.json": {
                "flows": flows,
                "receive_coverage": {"status": "complete"},
                "run_id": "te-run",
                "R_mbps": 94.999,
            },
            "protocol-validation.json": {
                "valid": True,
                "expected_counts": {"tcp": 11, "udp": 13},
                "tx_counts": {"tcp": 11, "udp": 13},
                "rx_counts": {"tcp": 11, "udp": 13},
                "mismatches": [],
                "missing": [],
                "matches_legacy_sorted_id_parity": False,
            },
            "validation-summary.json": {"checks": {"solve": solve}},
            "split-inter-phase-timing.json": {
                "socket_idle_acceptance": True,
                "actual_socket_idle_seconds": 151.0,
                "minimum_socket_idle_seconds": 150.0,
            },
            "baseline-run-clock.json": {"phases": {"baseline_end_at": capture_at - capture_offset}, "end_at": 1005.0},
            "te-run-clock.json": {"start_at": 1160.0},
            "baseline-iperf-process-exit.json": {"status": "all_iperf3_processes_exited"},
            "te-iperf-process-exit.json": {"status": "all_iperf3_processes_exited"},
            "te-socket-isolation.json": {"valid": True, "residual_total": 0, "listener_total": 24},
            "baseline-runtime-verification.json": {"valid": True, "qdisc": "noqueue"},
            "te-runtime-verification.json": {"valid": True, "qdisc": "noqueue"},
            "baseline-queue-capture.json": {
                "valid": True,
                "captured_at": capture_at,
                "queue_nodes": 66,
                "fresh_nodes_within_5s": 66,
                "nonzero_queue_links": 1,
            },
            "baseline-queues.json": queues,
            "plan.json": {
                "generated_at": 1006.0,
                "solver_input_as_of": solver_asof,
                "status": "PLAN_READY",
                "routes": routes,
                "link_metrics": [{"queue_bytes": 100.0, "solver_queue_bytes": 100.0}],
            },
            "policy-install.json": {
                "execution_status": "task1_installation_confirmed",
                "installed": 24,
                "expected": 24,
                "failed_or_missing": 0,
                "transport": "udp",
                "control_port": 6504,
            },
        }
        for filename, payload in payloads.items():
            (root / filename).write_text(json.dumps(payload), encoding="utf-8")

    def run_validator(self, root):
        output_path = root / "acceptance-checks.json"
        argv = [
            "validate_plan2_split.py",
            "--evidence-dir", str(root),
            "--output-json", str(output_path),
        ]
        with unittest.mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            rc = validate_plan2_split.main()
        return rc, json.loads(output_path.read_text(encoding="utf-8"))

    def solver_check(self, result):
        return next(row for row in result["checks"] if row["name"] == "solver_postexit_replayed_captured_baseline_snapshot")

    def run_solver_case(self, solver_delta=0.0, include_solver_asof=True, capture_offset=0.5):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self.write_evidence(root, solver_delta=solver_delta, include_solver_asof=include_solver_asof, capture_offset=capture_offset)
            return self.run_validator(root)

    def test_queue_capture_zero_offset_after_measurement_end_passes(self):
        rc, result = self.run_solver_case(solver_delta=0.0, capture_offset=0.0)
        self.assertEqual(rc, 0)
        self.assertTrue(result["overall_acceptance_passed"])
        queue_check = next(row for row in result["checks"] if row["name"] == "queue_capture_complete_nonempty_and_timely")
        self.assertTrue(queue_check["passed"])
        self.assertEqual(queue_check["details"]["ordering"]["queue_capture_offset_after_measurement_end"], 0.0)

    def test_solver_capture_time_difference_zero_passes(self):
        rc, result = self.run_solver_case(solver_delta=0.0)
        self.assertEqual(rc, 0)
        self.assertTrue(result["overall_acceptance_passed"])
        solver_check = self.solver_check(result)
        self.assertTrue(solver_check["passed"])
        self.assertEqual(solver_check["details"]["ordering"]["solver_as_of_minus_capture"], 0.0)

    def test_solver_capture_time_difference_within_tolerance_passes(self):
        rc, result = self.run_solver_case(solver_delta=5e-6)
        self.assertEqual(rc, 0)
        self.assertTrue(result["overall_acceptance_passed"])
        self.assertTrue(self.solver_check(result)["passed"])

    def test_solver_capture_time_difference_above_tolerance_is_rejected(self):
        rc, result = self.run_solver_case(solver_delta=2e-5)
        self.assertEqual(rc, 2)
        self.assertFalse(result["overall_acceptance_passed"])
        self.assertFalse(self.solver_check(result)["passed"])

    def test_missing_solver_capture_timestamp_is_rejected(self):
        rc, result = self.run_solver_case(include_solver_asof=False)
        self.assertEqual(rc, 2)
        self.assertFalse(result["overall_acceptance_passed"])
        solver_check = self.solver_check(result)
        self.assertFalse(solver_check["passed"])
        self.assertIsNone(solver_check["details"]["ordering"]["solver_as_of_minus_capture"])


if __name__ == "__main__":
    unittest.main()
