#!/usr/bin/env bash
# Start IB Gateway for the paper account under IBC. The login comes from the environment
# (TWS_USERID_PAPER, TWS_PASSWORD_PAPER). It is never logged and never written to the image or
# the repo: IBC's config goes to a file in memory. It does stay in the container's environment,
# so `docker inspect` on this machine shows it; anyone who can run Docker here can read it.
set -euo pipefail

: "${TWS_USERID_PAPER:?set TWS_USERID_PAPER in .env}"
: "${TWS_PASSWORD_PAPER:?set TWS_PASSWORD_PAPER in .env}"

ini_dir=/tmp/ibc            # /tmp is a tmpfs: nothing here reaches the disk
mkdir -p "$ini_dir" && chmod 700 "$ini_dir"
umask 077
{
  echo "IbLoginId=${TWS_USERID_PAPER}"
  echo "IbPassword=${TWS_PASSWORD_PAPER}"
  echo "TradingMode=paper"
  echo "ReadOnlyApi=no"
  echo "AcceptIncomingConnectionAction=reject"
  echo "AcceptNonBrokerageAccountWarning=yes"
  echo "ExistingSessionDetectedAction=primary"
  echo "AllowBlindTrading=no"
  echo "OverrideTwsApiPort=4002"
  echo "CommandServerPort=0"
  if [[ -n "${IBC_RESTART_TIME:-}" ]]; then echo "AutoRestartTime=${IBC_RESTART_TIME}"; fi
} > "$ini_dir/config.ini"
unset TWS_PASSWORD_PAPER

# Xvfb will not create /tmp/.X11-unix unless it is root; compose mounts that path as a tmpfs.
Xvfb :1 -screen 0 1024x768x16 -nolisten tcp &
# Relay the API to the container's network; compose publishes it on the host's 127.0.0.1 only.
socat TCP-LISTEN:4004,fork,reuseaddr TCP:127.0.0.1:4002 &

# IBC appends /java to --java-path, so this must be the directory that contains the binary.
java_bin="/opt/ibgateway/Jts/ibgateway/${IBG_VERSION}/jre/bin"
exec /opt/ibc/scripts/ibcstart.sh "${IBG_VERSION}" --gateway --mode=paper \
  --tws-path=/opt/ibgateway/Jts --tws-settings-path=/home/ibg/Jts \
  --ibc-path=/opt/ibc --ibc-ini="$ini_dir/config.ini" \
  --java-path="$java_bin"
