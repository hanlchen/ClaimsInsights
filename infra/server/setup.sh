#!/bin/bash
# Prepares the server. Safe to run again. Run as root with the page's host name as $1 and the uv version as $2.
set -euo pipefail
HOST="$1"; UV="$2"
export DEBIAN_FRONTEND=noninteractive
cloud-init status --wait >/dev/null 2>&1 || true
apt-get -o DPkg::Lock::Timeout=300 -qq update
apt-get -o DPkg::Lock::Timeout=300 -qq -y install caddy python3.12-venv curl >/dev/null
id claims >/dev/null 2>&1 || useradd --system --home-dir /opt/claims --shell /usr/sbin/nologin claims
install -d -o claims -g claims /opt/claims /opt/claims/releases /opt/claims/shared /opt/claims/shared/logs
install -d -o root -g claims -m 750 /etc/claims
if ! /usr/local/bin/uv --version 2>/dev/null | grep -q "$UV"; then
  curl -LsSf "https://astral.sh/uv/$UV/install.sh" | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh >/dev/null 2>&1
fi
curl -fsS https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o /etc/claims/rds.pem && chmod 644 /etc/claims/rds.pem

cat > /etc/caddy/Caddyfile <<EOF
$HOST {
	header Strict-Transport-Security "max-age=604800"
	reverse_proxy localhost:8501
}
EOF

cat > /etc/systemd/system/claims.service <<EOF
[Unit]
Description=Claims Insights
After=network-online.target
Wants=network-online.target
[Service]
User=claims
WorkingDirectory=/opt/claims/current
EnvironmentFile=/etc/claims/app.env
ExecStart=/opt/claims/current/.venv/bin/python -m streamlit run app/streamlit_app.py --server.port 8501 --server.headless true --secrets.files /etc/claims/secrets.toml --browser.serverAddress $HOST
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/opt/claims/shared
ProtectHome=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/claims-health.service <<EOF
[Unit]
Description=Check Claims Insights and tell AWS
[Service]
Type=oneshot
User=claims
WorkingDirectory=/opt/claims/current
EnvironmentFile=/etc/claims/app.env
ExecStart=/opt/claims/current/.venv/bin/python -m claims.health --report https://$HOST
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/opt/claims/shared
ProtectHome=true
PrivateTmp=true
EOF

cat > /etc/systemd/system/claims-health.timer <<EOF
[Unit]
Description=Every 5 minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=10s
[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable -q claims.service claims-health.timer caddy
systemctl restart caddy
echo "server ready"
