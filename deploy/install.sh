#!/bin/sh
# Provision a Pi as the controller for one approach. Run as root:
#   sudo sh deploy/install.sh
# then edit /etc/flextraff/edge.json and /etc/flextraff/edge.env and
#   sudo systemctl restart flextraff-edge
set -eu
id flextraff >/dev/null 2>&1 || useradd --system --groups gpio --home /opt/flextraff-edge flextraff
mkdir -p /opt/flextraff-edge /etc/flextraff
cp -r flextraff_edge requirements.txt /opt/flextraff-edge/
python3 -m venv /opt/flextraff-edge/.venv
/opt/flextraff-edge/.venv/bin/pip install -r /opt/flextraff-edge/requirements.txt
[ -f /etc/flextraff/edge.json ] || cp deploy/edge.example.json /etc/flextraff/edge.json
[ -f /etc/flextraff/edge.env ] || install -m 600 deploy/flextraff-edge.env.example /etc/flextraff/edge.env
chown -R flextraff /opt/flextraff-edge
chown flextraff /etc/flextraff/edge.env
cp deploy/flextraff-edge.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable flextraff-edge
# Every Pi of a junction must keep NTP time: the junction runs one wall-clock schedule
timedatectl set-ntp true
echo "Installed. Set junction_id and approach in /etc/flextraff/edge.json, the secrets in edge.env, then: systemctl restart flextraff-edge"
