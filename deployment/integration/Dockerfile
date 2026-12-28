# Integration image with standalone IS-IS traffic sources, GROUND_CTRL UDP 6504
# policy delivery, per-flow TCP/UDP mixed traffic, SRv6-safe TCP MSS (1200) and
# kernel --fq-rate pacing.
#
# Build from repository root:
#   ./deployment/integration/build.sh
ARG BASE_IMAGE=integration:latest
FROM ${BASE_IMAGE}

ARG GIT_COMMIT=unknown
ARG BUILD_DATE=unknown

LABEL org.opencontainers.image.title="integration-ground-ext-v3" \
      org.opencontainers.image.description="LEO TE 66-star integration image with standalone IS-IS traffic source (eth5), ground feeder (eth0), and mixed TCP/UDP (--fq-rate, MSS 1200)" \
      org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.leo-te.role="integration" \
      org.leo-te.external-traffic-sources="true" \
      org.leo-te.satellite-feeder-iface="eth0" \
      org.leo-te.satellite-traffic-source-iface="eth5"

COPY run_integrate.sh /LEO_TE_Controller/run_integrate.sh
COPY integration /LEO_TE_Controller/integration
COPY throughput /LEO_TE_Controller/throughput
COPY python_te_solver /LEO_TE_Controller/python_te_solver
COPY config/controller.yaml /LEO_TE_Controller/config/controller.yaml
COPY config/controller_integrate.yaml /LEO_TE_Controller/config/controller_integrate.yaml
COPY deployment/integration/route_monitor.sh /route_monitor.sh
COPY deployment/node-ops/clear_srv6.sh /clear_srv6.sh
COPY deployment/node-ops/monitor_6504.sh /monitor_6504.sh
COPY tests/fixtures/traffic_source_v3/demands_ext12.json /demands_ext12.json
COPY tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json /demands_ext12_v3_tcp.json
COPY tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json /demands_v3.json

RUN chmod 0755 /route_monitor.sh /clear_srv6.sh /monitor_6504.sh /configure_node66.sh /LEO_TE_Controller/run_integrate.sh /LEO_TE_Controller/throughput/bin/* \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B -m py_compile \
         /LEO_TE_Controller/integration/benchmark_prepare_integrate.py \
         /LEO_TE_Controller/integration/benchmark_workflow_integrate.py \
         /LEO_TE_Controller/integration/lsdb_integrate.py \
         /LEO_TE_Controller/integration/lyapunov_solver_integrate.py \
         /LEO_TE_Controller/integration/manual_integrate.py \
         /LEO_TE_Controller/integration/network_fallback_integrate.py \
         /LEO_TE_Controller/integration/node_ops_integrate.py \
         /LEO_TE_Controller/integration/policy_apply_integrate.py \
         /LEO_TE_Controller/integration/queue_agent_integrate.py \
         /LEO_TE_Controller/integration/queue_db_integrate.py \
         /LEO_TE_Controller/integration/throughput_store_integrate.py \
         /LEO_TE_Controller/throughput/bin/leo_throughput_agent.py \
         /LEO_TE_Controller/throughput/bin/iperf3_wrap.py \
         /LEO_TE_Controller/throughput/lib/leo_throughput/redis_client.py \
         /LEO_TE_Controller/throughput/lib/leo_throughput/redis_source.py \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B /LEO_TE_Controller/integration/manual_integrate.py --help >/dev/null \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B /LEO_TE_Controller/integration/benchmark_prepare_integrate.py --help >/dev/null \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B /LEO_TE_Controller/throughput/bin/leo_throughput_agent.py --help >/dev/null \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B /LEO_TE_Controller/throughput/bin/iperf3_wrap.py --help >/dev/null \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B - <<'PY'
import json
d = json.load(open('/demands_ext12_v3_tcp.json', encoding='utf-8'))
tcp = sum(1 for x in d if x.get('protocol') == 'tcp')
udp = sum(1 for x in d if x.get('protocol') == 'udp')
assert len(d) == 24 and tcp == 11 and udp == 13, (len(d), tcp, udp)
print(f'integration-image-smoke-ok flows={len(d)} tcp={tcp} udp={udp}')
PY
