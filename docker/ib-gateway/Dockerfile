# IB Gateway + IBC for the IBKR paper account. Built by `uv run p2p gateway build` from the
# versions and checksums in versions.lock; no third-party image is involved.
# IBKR ships Gateway for Linux x86-64 only, so on Apple Silicon this runs under Rosetta.
ARG BASE_IMAGE
FROM --platform=linux/amd64 ${BASE_IMAGE}

ARG IBG_CHANNEL
ARG IBG_VERSION
ARG IBG_SHA256
ARG IBC_VERSION
ARG IBC_SHA256

RUN test -n "${IBG_VERSION}" && test -n "${IBG_SHA256}" && test -n "${IBC_SHA256}" \
    || (echo "versions.lock isn't pinned: run 'uv run p2p gateway pin' first" >&2; exit 1)

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl unzip xvfb socat \
      libxtst6 libxrender1 libxi6 libgtk-3-0 tini \
 && rm -rf /var/lib/apt/lists/*

# IB Gateway, from IBKR, checked against the pinned sha256.
# The quiet installer records its extract dir in .install4j/inst_jre.cfg; rewrite that to the
# installed JRE so IBC does not look for /tmp/ibgateway.sh.*.dir/jre at runtime.
RUN curl -fsSL -o /tmp/ibgateway.sh \
      "https://download2.interactivebrokers.com/installers/ibgateway/${IBG_CHANNEL}-standalone/ibgateway-${IBG_CHANNEL}-standalone-linux-x64.sh" \
 && echo "${IBG_SHA256}  /tmp/ibgateway.sh" | sha256sum -c - \
 && sh /tmp/ibgateway.sh -q -dir "/opt/ibgateway/Jts/ibgateway/${IBG_VERSION}" \
 && rm /tmp/ibgateway.sh \
 && jre="/opt/ibgateway/Jts/ibgateway/${IBG_VERSION}/jre" \
 && test -x "$jre/bin/java" \
 && echo "$jre" > "/opt/ibgateway/Jts/ibgateway/${IBG_VERSION}/.install4j/inst_jre.cfg"

# IBC, from its GitHub release, checked against the pinned sha256.
RUN curl -fsSL -o /tmp/ibc.zip \
      "https://github.com/IbcAlpha/IBC/releases/download/${IBC_VERSION}/IBCLinux-${IBC_VERSION}.zip" \
 && echo "${IBC_SHA256}  /tmp/ibc.zip" | sha256sum -c - \
 && mkdir -p /opt/ibc && unzip -q /tmp/ibc.zip -d /opt/ibc && rm /tmp/ibc.zip \
 && chmod +x /opt/ibc/*.sh /opt/ibc/scripts/*.sh

RUN useradd --create-home --uid 1000 ibg && mkdir -p /home/ibg/Jts && chown -R ibg /home/ibg
COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh

ENV IBG_VERSION=${IBG_VERSION} DISPLAY=:1
USER ibg
WORKDIR /home/ibg
# The API, relayed by socat because Gateway only accepts connections from its own localhost.
EXPOSE 4004
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
  CMD bash -c '</dev/tcp/127.0.0.1/4002' || exit 1
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
