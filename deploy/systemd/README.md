# Single-Host Linux Deployment (Ubuntu 24.04 LTS + systemd + Asterisk 20)

> **Supported OS:** **Ubuntu 24.04 LTS** is the sole supported install target (ships Python 3.12 and Asterisk 20 in standard apt repos).
> **Status:** Generated config syntax, permissions, and packaged prompts are checked by `make install-check`; live Asterisk e2e is automated via `scripts/e2e_asterisk.sh` on a Linux host with Asterisk 20.

## Install Steps (Ubuntu 24.04 LTS)

```bash
# 1. Install system packages (including espeak-ng for spoken disclosure/owner-accept prompts)
sudo apt-get update
sudo apt-get install -y asterisk python3.12 python3.12-venv sox espeak-ng

# 2. Create service account (primary group: phoneassistant, supplementary group: asterisk)
sudo useradd --system --home-dir /var/lib/phone-assistant --shell /usr/sbin/nologin -G asterisk phoneassistant

# 3. Provision directories: code/venv ROOT-OWNED (read-only to service); state/spool writable
sudo mkdir -p /opt/ai-phone-assistant /etc/phone-assistant /var/lib/phone-assistant \
  /var/spool/asterisk/callrec/ai /var/spool/asterisk/callrec/done /usr/share/asterisk/sounds/custom
sudo chown -R root:root /opt/ai-phone-assistant
sudo chown -R phoneassistant:asterisk /var/lib/phone-assistant /var/spool/asterisk/callrec
sudo chmod 2770 /var/spool/asterisk/callrec /var/spool/asterisk/callrec/ai /var/spool/asterisk/callrec/done
sudo chgrp asterisk /var/spool/asterisk /var/spool/asterisk/outgoing
sudo chmod 2770 /var/spool/asterisk /var/spool/asterisk/outgoing

# 4. Stage ONLY the explicit release allowlist (NEVER copies .env/config.yaml/JSON secrets, NEVER recursive chmod)
sudo python3.12 scripts/stage_release.py --src . --dest /opt/ai-phone-assistant/src-repo
sudo chown -R root:root /opt/ai-phone-assistant/src-repo
sudo python3.12 -m venv /opt/ai-phone-assistant/.venv
sudo /opt/ai-phone-assistant/.venv/bin/pip install "/opt/ai-phone-assistant/src-repo[stt-whisper]"
sudo chown -R root:root /opt/ai-phone-assistant/.venv

# 5. Configure config.yaml and .env (0640 root:phoneassistant — readable by Group=phoneassistant units!)
sudo cp /opt/ai-phone-assistant/src-repo/config.example.yaml /etc/phone-assistant/config.yaml
sudo cp /opt/ai-phone-assistant/src-repo/.env.example /etc/phone-assistant/.env
sudo chown root:phoneassistant /etc/phone-assistant/config.yaml /etc/phone-assistant/.env
sudo chmod 0640 /etc/phone-assistant/config.yaml /etc/phone-assistant/.env
# Edit /etc/phone-assistant/config.yaml and /etc/phone-assistant/.env (replace ALL placeholder secrets!)
# Place your GCP service account JSON at /etc/phone-assistant/gcp-sa.json:
#   sudo chown root:phoneassistant /etc/phone-assistant/gcp-sa.json && sudo chmod 0640 /etc/phone-assistant/gcp-sa.json

# 6. Generate intelligible spoken disclosure & owner-accept prompts
sudo /opt/ai-phone-assistant/.venv/bin/python /opt/ai-phone-assistant/src-repo/scripts/generate_sounds.py \
  --config /etc/phone-assistant/config.yaml --out-dir /usr/share/asterisk/sounds/custom

# 7. Render Asterisk configs (0640 root:asterisk for pjsip.conf/manager.conf) and reload
sudo bash -c 'set -a && source /etc/phone-assistant/.env && set +a && \
  /opt/ai-phone-assistant/.venv/bin/phone-asterisk-config \
    --config /etc/phone-assistant/config.yaml --out-dir /etc/asterisk --owner root --group asterisk'
sudo asterisk -rx "core reload"

# 8. Verify under the ACTUAL unit identity (Group=phoneassistant + SupplementaryGroups=asterisk)
sudo -u phoneassistant -g phoneassistant test -r /etc/phone-assistant/config.yaml && echo "config readable"
sudo -u phoneassistant -g phoneassistant bash -lc 'set -a && source /etc/phone-assistant/.env && set +a && /opt/ai-phone-assistant/.venv/bin/python -c "import google.auth; creds, proj = google.auth.default(); print(\"ADC ok:\", proj)"'
sudo -u phoneassistant asterisk -rx "module show like audiosocket"
sudo -u phoneassistant asterisk -rx "pjsip show endpoints"

# 9. Enable systemd services
sudo cp /opt/ai-phone-assistant/src-repo/deploy/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now phone-agent phone-ui phone-worker
```

## Firewall & Twilio Checklist

- **Firewall:** Allow UDP `5062` from Twilio signaling CIDRs only, and UDP `10000-20000` (RTP) from Twilio media IPs. Never expose `5038` (AMI), `9092` (AudioSocket), `9093` (Control API), or `8790` (UI — place behind HTTPS reverse proxy or Tailscale).
- **Twilio Elastic SIP Trunk:** Configure Origination URI `sip:<your-static-ip>:5062`, Termination IP ACL containing `<your-static-ip>/32`, and associate your US DID.
