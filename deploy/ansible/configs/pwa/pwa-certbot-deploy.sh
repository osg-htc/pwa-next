#!/bin/bash
# Managed by Ansible (playbooks/pwa.yaml, configs/pwa/pwa-certbot-deploy.sh).
# certbot deploy hook for pwa-next hosts that get their own Let's Encrypt certificate
# (pwa_certbot_names). certbot runs it after each new certificate, with RENEWED_LINEAGE set.
#
# Apache reads /etc/grid-security/http (ssl.conf, set by hostcert.yaml). hostcert.yaml also copies
# this host's certificate from the site's certificate directory on every Ansible run, so the new
# certificate goes there too (web and grid file names), or the next run would put the old one back.
set -euo pipefail
lineage=${RENEWED_LINEAGE:?run by certbot, with RENEWED_LINEAGE set}
node=$(uname -n)
store=/atlas/data08/manage/hostcert

# Refuse a certificate that does not match its key.
cert_pub=$(openssl x509 -noout -pubkey -in "$lineage/fullchain.pem" | sha256sum)
key_pub=$(openssl pkey -pubout -in "$lineage/privkey.pem" | sha256sum)
[ "$cert_pub" = "$key_pub" ] || { echo "certificate and key in $lineage do not match" >&2; exit 1; }

# This host first, so Apache gets the new certificate even if the shared directory is unavailable.
install -m 0644 -o root -g root "$lineage/fullchain.pem" /etc/grid-security/http/httpcert.pem
install -m 0400 -o root -g root "$lineage/privkey.pem" /etc/grid-security/http/httpkey.pem
systemctl reload httpd

# Group 10 is wheel on the file server; the site's /etc/group on these hosts has no wheel entry.
for prefix in http- ""; do
    install -m 0660 -o root -g 10 "$lineage/fullchain.pem" "$store/${prefix}${node}.pem"
    install -m 0660 -o root -g 10 "$lineage/privkey.pem" "$store/${prefix}${node}-key.pem"
done
echo "installed $(openssl x509 -noout -serial -enddate -in "$lineage/fullchain.pem" | tr '\n' ' ')for $node"
