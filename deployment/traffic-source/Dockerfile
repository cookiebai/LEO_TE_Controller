# Standalone universal traffic source (clean multi-stage build from base FRR image).
# Builds directly from this Git repository with zero dependency on historical
# leo-traffic-source images.
#
# Build from repository root:
#   ./deployment/traffic-source/build.sh
ARG PYDEPS_IMAGE=integration:latest
ARG BASE_IMAGE=realssd/satellite-router:scale-controlfix-20261121

FROM ${PYDEPS_IMAGE} AS pydeps

FROM ${BASE_IMAGE}

ARG GIT_COMMIT=unknown
ARG BUILD_DATE=unknown

LABEL org.opencontainers.image.title="leo-traffic-source" \
      org.opencontainers.image.description="Standalone IS-ISv6 leaf traffic source with per-flow TCP/UDP (--fq-rate, MSS 1200) connecting to satellite eth5" \
      org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.leo-te.role="standalone-traffic-source" \
      org.leo-te.isis-leaf="true" \
      org.leo-te.srv6-locator="none" \
      org.leo-te.satellite-attach-iface="eth5"

# Copy lightweight pure-Python runtime deps from integration image (no heavy MILP solver stack).
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/redis /usr/local/lib/python3.10/dist-packages/redis
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/redis-5.0.1.dist-info /usr/local/lib/python3.10/dist-packages/redis-5.0.1.dist-info
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/async_timeout /usr/local/lib/python3.10/dist-packages/async_timeout
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/async_timeout-5.0.1.dist-info /usr/local/lib/python3.10/dist-packages/async_timeout-5.0.1.dist-info
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/yaml /usr/local/lib/python3.10/dist-packages/yaml
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/_yaml /usr/local/lib/python3.10/dist-packages/_yaml
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/PyYAML-6.0.2.dist-info /usr/local/lib/python3.10/dist-packages/PyYAML-6.0.2.dist-info
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/networkx /usr/local/lib/python3.10/dist-packages/networkx
COPY --from=pydeps /usr/local/lib/python3.10/dist-packages/networkx-3.2.1.dist-info /usr/local/lib/python3.10/dist-packages/networkx-3.2.1.dist-info

# Copy business logic directly from this Git repository.
COPY run_integrate.sh /LEO_TE_Controller/run_integrate.sh
COPY integration /LEO_TE_Controller/integration
COPY throughput /LEO_TE_Controller/throughput
COPY config/controller.yaml /LEO_TE_Controller/config/controller.yaml
COPY config/controller_integrate.yaml /LEO_TE_Controller/config/controller_integrate.yaml
COPY udp_flow_probe.py /LEO_TE_Controller/udp_flow_probe.py
COPY tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json /demands_ext12_v3_tcp.json
COPY tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json /demands_v3.json
COPY deployment/traffic-source/traffic_source_init.py /usr/local/bin/traffic_source_init.py
COPY deployment/traffic-source/start-traffic-source.sh /usr/local/bin/start-traffic-source.sh
COPY deployment/node-ops/clear_srv6.sh /clear_srv6.sh
COPY deployment/node-ops/monitor_6504.sh /monitor_6504.sh

RUN sed -i 's/^isisd=.*/isisd=yes/' /etc/frr/daemons \
    && chmod 0755 /usr/local/bin/traffic_source_init.py /usr/local/bin/start-traffic-source.sh \
    && chmod 0755 /clear_srv6.sh /monitor_6504.sh /LEO_TE_Controller/run_integrate.sh /LEO_TE_Controller/throughput/bin/* \
    && ln -sf /LEO_TE_Controller/throughput/bin/leo_throughput_agent.py /usr/local/bin/leo_throughput_agent.py \
    && ln -sf /LEO_TE_Controller/throughput/bin/udp_probe_dualstack.py /usr/local/bin/udp_probe_dualstack.py \
    && ln -sf /LEO_TE_Controller/throughput/bin/native_tcp.py /usr/local/bin/native_tcp.py \
    && ln -sf /LEO_TE_Controller/throughput/bin/iperf3_wrap.py /usr/local/bin/iperf3_wrap.py \
    && ln -sf /LEO_TE_Controller/udp_flow_probe.py /usr/local/bin/udp_flow_probe.py \
    && mkdir -p /run/traffic-source /run/leo-te /var/log/frr \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B -m py_compile \
         /usr/local/bin/traffic_source_init.py \
         /LEO_TE_Controller/integration/node_ops_integrate.py \
         /LEO_TE_Controller/throughput/bin/leo_throughput_agent.py \
         /LEO_TE_Controller/throughput/bin/iperf3_wrap.py \
         /LEO_TE_Controller/throughput/lib/leo_throughput/redis_client.py \
         /LEO_TE_Controller/throughput/lib/leo_throughput/redis_source.py \
    && PYTHONDONTWRITEBYTECODE=1 python3 -B - <<'PY'
import json, redis, yaml, networkx
d = json.load(open('/demands_ext12_v3_tcp.json', encoding='utf-8'))
tcp = sum(1 for x in d if x.get('protocol') == 'tcp')
udp = sum(1 for x in d if x.get('protocol') == 'udp')
assert len(d) == 24 and tcp == 11 and udp == 13
print('traffic-source-clean-smoke-ok', redis.__version__, yaml.__version__, networkx.__version__, f'tcp={tcp} udp={udp}')
PY

ENV PYTHONPATH=/LEO_TE_Controller \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRAFFIC_ISIS_MODE=auto \
    TRAFFIC_DETECT_TIMEOUT=30

CMD ["/usr/local/bin/start-traffic-source.sh"]
