#!/usr/bin/env bash
# Dedicated Ubuntu 24.04 host. Run in an interactive root terminal.
set -euo pipefail
umask 022
[[ $EUID == 0 && -t 1 ]] || { echo "请在交互式 root 终端执行"; exit 1; }
address=${1:?需要公网 IPv4 地址}
python3 -c 'import ipaddress,sys; ip=ipaddress.IPv4Address(sys.argv[1]); assert ip.is_global' "$address"
curl --fail --silent --show-error http://127.0.0.1:8090/healthz >/dev/null
site=/etc/nginx/conf.d/fanren-remote.conf
challenge=/etc/nginx/conf.d/fanren-acme.conf
auth=/etc/nginx/fanren.htpasswd
root=/var/www/fanren-acme
cert=/etc/letsencrypt/live/fanren-desk
if [[ -e "$challenge" ]]; then
  grep -Fqx "    server_name $address;" "$challenge" || { echo "已绑定其他地址"; exit 1; }
elif [[ -e /etc/nginx/nginx.conf || -n $(ss -H -ltn '( sport = :80 or sport = :443 )') ]]; then
  echo "已有 Web 服务，请保留现有站点并单独配置反向代理"
  exit 1
fi
if [[ ! -e "$challenge" ]]; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y nginx apache2-utils snapd
  if [[ $(readlink /etc/nginx/sites-enabled/default || true) == /etc/nginx/sites-available/default ]]; then
    unlink /etc/nginx/sites-enabled/default
  fi
  install -d -m 0755 "$root"
  cat >"$challenge" <<CONF
server {
    listen 80 default_server;
    server_name $address;
    location ^~ /.well-known/acme-challenge/ { root $root; }
    location / { return 308 https://$address\$request_uri; }
}
CONF
fi
nginx -t
systemctl enable --now nginx
systemctl reload nginx
if LC_ALL=C ufw status | grep -q '^Status: active'; then
  ufw allow 80/tcp
  ufw allow 443/tcp
fi
if [[ ! -x /snap/bin/certbot ]]; then
  snap install --classic certbot
fi
install -d -m 0755 /etc/letsencrypt/renewal-hooks/deploy
hook=/etc/letsencrypt/renewal-hooks/deploy/fanren-nginx
cat >"$hook" <<'HOOK'
#!/bin/sh
/usr/sbin/nginx -t && /usr/bin/systemctl reload nginx
HOOK
chmod 0755 "$hook"
/snap/bin/certbot certonly --non-interactive --agree-tos --register-unsafely-without-email \
  --webroot -w "$root" --cert-name fanren-desk --preferred-profile shortlived \
  --ip-address "$address" --keep-until-expiring
openssl x509 -in "$cert/fullchain.pem" -checkip "$address" -noout
if [[ ! -e "$auth" || ${2:-} == --rotate ]]; then
  password=$(openssl rand -hex 18)
  temp=$(mktemp /etc/nginx/fanren-pass.XXXXXX)
  trap 'rm -f "$temp"' EXIT
  printf '%s\n' "$password" | htpasswd -i -B -C 10 -c "$temp" fanren
  chown root:www-data "$temp"
  chmod 0640 "$temp"
  mv "$temp" "$auth"
  echo "账号 fanren，密码仅显示一次，请立即存入密码管理器"
  printf '%s\n' "$password"
fi
cat >"$site" <<'CONF'
limit_req_zone $binary_remote_addr zone=fanren_limit:10m rate=2r/s;
server {
    listen 443 ssl default_server;
    server_name _;
    ssl_certificate /etc/letsencrypt/live/fanren-desk/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/fanren-desk/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    add_header X-Frame-Options DENY always;
    add_header Cache-Control "private, no-store" always;
    limit_req zone=fanren_limit burst=10 nodelay;
    limit_req_status 429;
    auth_basic "Fanren Desk";
    auth_basic_user_file /etc/nginx/fanren.htpasswd;
    location / {
        limit_except GET { deny all; }
        proxy_set_header Authorization "";
        proxy_set_header Cookie "";
        proxy_set_header Host 127.0.0.1;
        proxy_pass http://127.0.0.1:8090;
    }
}
CONF
nginx -t
systemctl reload nginx
sleep 1
url="https://$address"
for route in / /neon /biz /api/snapshot /api/health/markets /api/reconciliation; do
  code=$(curl --noproxy '*' --connect-to "$address:443:127.0.0.1:443" -sS -o /dev/null -w '%{http_code}' "$url$route")
  [[ $code == 401 ]] || { echo "未认证请求检查失败 $route $code"; exit 1; }
done
if [[ -n ${password:-} ]]; then
  printf 'user = "fanren:%s"\n' "$password" | curl --config - --noproxy '*' \
    --connect-to "$address:443:127.0.0.1:443" -fsS "$url/api/snapshot" -o /dev/null
  unset password
fi
echo "本机 HTTPS 验证通过，请在外网访问 $url/neon 或 $url/biz"
