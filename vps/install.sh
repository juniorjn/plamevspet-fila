#!/usr/bin/env bash
# Instalador do publicador da fila @plamevspet (Ubuntu 24.04 ou 26.04, rodar como root).
#
# Antes de rodar:
#   1. a chave de implantação já existe em /root/.ssh/fila_deploy (veja o README);
#   2. o repositório já foi clonado em /opt/fila/repo.
#
# Uso:  bash /opt/fila/repo/vps/install.sh
set -euo pipefail

REPO_DIR=/opt/fila/repo
MEDIA_DIR=/srv/fila/media
HOME_DIR=/var/lib/fila
CONF=/etc/fila/config.env

[ "$(id -u)" -eq 0 ] || { echo "Rode como root (sudo)."; exit 1; }
[ -d "$REPO_DIR/.git" ] || { echo "Repositório não encontrado em $REPO_DIR. Veja o README."; exit 1; }
[ -f /root/.ssh/fila_deploy ] || { echo "Chave /root/.ssh/fila_deploy não encontrada. Veja o README."; exit 1; }

echo "==> Fuso horário de São Paulo"
timedatectl set-timezone America/Sao_Paulo

echo "==> Pacotes"
export DEBIAN_FRONTEND=noninteractive
# Numa VPS nova, as atualizações automáticas costumam estar rodando: espera até 20 min.
APT="apt-get -o DPkg::Lock::Timeout=1200"
echo "    (se as atualizações automáticas estiverem rodando, aguardo elas terminarem)"
$APT update -q
$APT install -y -q python3 git caddy ufw unattended-upgrades curl
dpkg-reconfigure -f noninteractive unattended-upgrades

echo "==> Usuário de serviço 'fila'"
id fila >/dev/null 2>&1 || useradd --system --home-dir "$HOME_DIR" --create-home --shell /usr/sbin/nologin fila
mkdir -p "$MEDIA_DIR" /etc/fila "$HOME_DIR/.ssh"
install -m 600 /root/.ssh/fila_deploy "$HOME_DIR/.ssh/id_ed25519"
install -m 644 /root/.ssh/fila_deploy.pub "$HOME_DIR/.ssh/id_ed25519.pub"
ssh-keyscan -t ed25519 github.com > "$HOME_DIR/.ssh/known_hosts" 2>/dev/null
chown -R fila:fila "$HOME_DIR" "$MEDIA_DIR" "$REPO_DIR"
chmod 700 "$HOME_DIR/.ssh"
chmod 755 /srv/fila "$MEDIA_DIR"
sudo -u fila git -C "$REPO_DIR" config user.name "VPS publicador"
sudo -u fila git -C "$REPO_DIR" config user.email "publicador@vps.local"

echo "==> Endereço público das mídias"
IP=$(curl -4 -fsS https://api.ipify.org || hostname -I | awk '{print $1}')
DOMAIN="${IP//./-}.sslip.io"
cat > /etc/caddy/Caddyfile <<EOF
$DOMAIN {
	root * $MEDIA_DIR
	file_server
	header -Server
}
EOF
systemctl enable --now caddy
systemctl reload caddy || systemctl restart caddy

echo "==> Configuração"
[ -f "$CONF" ] || install -m 640 -o root -g fila "$REPO_DIR/vps/config.env.exemplo" "$CONF"
chown root:fila "$CONF"; chmod 640 "$CONF"
if ! grep -q '^REPO_URL=.\+' "$CONF"; then
  REPO_URL=$(sudo -u fila git -C "$REPO_DIR" remote get-url origin)
  sed -i "s|^REPO_URL=.*|REPO_URL=$REPO_URL|" "$CONF"
fi
if ! grep -q '^NTFY_TOPIC=.\+' "$CONF"; then
  TOPIC="plamevspet-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "s|^NTFY_TOPIC=.*|NTFY_TOPIC=$TOPIC|" "$CONF"
fi
sed -i "s|^MEDIA_BASE_URL=.*|MEDIA_BASE_URL=https://$DOMAIN|" "$CONF"

echo "==> Firewall"
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

echo "==> Serviços do systemd"
install -m 644 "$REPO_DIR"/vps/systemd/*.service "$REPO_DIR"/vps/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now fila.timer fila-saude.timer

TOPIC=$(grep '^NTFY_TOPIC=' "$CONF" | cut -d= -f2)
cat <<EOF

============================================================
 Instalação concluída.

 Mídias públicas em:  https://$DOMAIN
 Alertas no celular:  instale o app "ntfy" e assine o tópico
                      $TOPIC

 Falta preencher IG_USER_ID e ACCESS_TOKEN em $CONF:
     nano $CONF
 Depois teste:
     sudo -u fila bash -c 'set -a; . $CONF; python3 $REPO_DIR/vps/fila.py saude'
     sudo -u fila bash -c 'set -a; . $CONF; python3 $REPO_DIR/vps/fila.py testar-alerta'
============================================================
EOF
