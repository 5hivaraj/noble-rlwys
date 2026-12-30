# Deploy the railway inventory to its own EC2 instance

The site and its API run together on `pearl-railway-server`. The private Mumbai bucket
`pearl-railway-photos` stores `index.json` and the uploaded JPEGs under `photos/`.
Visitors see photos through the website; they do not get direct S3 access.

Use the existing EC2 instance profile `pearl-railway-server`. It needs `s3:ListBucket`
on this bucket and `s3:GetObject`, `s3:PutObject`, and `s3:DeleteObject` on its objects.
Leave S3 Block Public Access on. Don't create AWS access keys or change the Signox instance.
Run only **one** copy of the service against this bucket; don't edit `index.json` by hand.

## 1. Copy the application and the existing photo backup

Keep the original `photo-store` as a backup on your computer. From PowerShell in this
project folder, replace `FULL_PATH_TO_KEY` and `YOUR_CURRENT_EC2_HOST`:

```powershell
tar -czf "$env:TEMP\pearl-railway.tar.gz" index.html styles.css app.js admin.html admin.css admin.js pearl-logo.png pearl-logo-light.png station-bg.jpg train-sprite.jpg train-sprite.png assets data server.py photo_storage.py inventory_storage.py catalogue_export.py access_control.py requirements.txt deploy photo-store/index.json photo-store/files
scp -i "FULL_PATH_TO_KEY" "$env:TEMP\pearl-railway.tar.gz" "ubuntu@YOUR_CURRENT_EC2_HOST:~/"
```

The bundle intentionally excludes `photo-store/password.txt`, the virtual environment,
and any AWS or SSH credentials.

## 2. Install and import on the new Ubuntu server

Run these commands in the SSH terminal for `pearl-railway-server`:

```bash
sudo apt-get update
sudo apt-get install -y python3-venv nginx certbot
mkdir -p ~/pearl-railway-release
tar -xzf ~/pearl-railway.tar.gz -C ~/pearl-railway-release
cd ~/pearl-railway-release
sudo install -d /opt/pearl-railway
sudo cp -r index.html styles.css app.js admin.html admin.css admin.js *.png *.jpg assets data server.py photo_storage.py inventory_storage.py catalogue_export.py access_control.py requirements.txt deploy /opt/pearl-railway/
sudo python3 -m venv /opt/pearl-railway/.venv
sudo /opt/pearl-railway/.venv/bin/python -m pip install -r /opt/pearl-railway/requirements.txt
```

Before starting the service, run the one-time import as `ubuntu`. It uses the instance
profile, keeps the original photo IDs and metadata, and does not change the local backup.
If interrupted, rerun it before starting the service. It will not overwrite a different
S3 index. Do not rerun it against a live app after the photo list has changed.

```bash
PHOTO_BUCKET=pearl-railway-photos AWS_DEFAULT_REGION=ap-south-1 \
  /opt/pearl-railway/.venv/bin/python /opt/pearl-railway/server.py migrate-photos ./photo-store
```

## 3. Start the app as a service

Create a dedicated Linux user and a root-only environment file:

```bash
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin pearl-railway
sudo install -m 600 /dev/null /etc/pearl-railway.env
sudoedit /etc/pearl-railway.env
```

Add `PHOTO_UPLOAD_PASSWORD=` followed by a new strong password. Use a password manager
and never reuse the old local password or paste the new one into chat. An alphanumeric
random password avoids systemd environment-file quoting issues. Only run the `install`
command for this file on first setup; it would empty an existing file.

```bash
sudo install -m 644 /opt/pearl-railway/deploy/pearl-railway.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pearl-railway
sudo systemctl status pearl-railway --no-pager
curl --fail http://127.0.0.1:8765/api/photos
```

The last command should return the imported photo list. If the service fails, check
`sudo journalctl -u pearl-railway -n 50 --no-pager`. The app listens only on localhost;
do not open port 8765 in the EC2 security group.

## 4. Set DNS and enable HTTPS

Associate a stable Elastic IP with **this EC2 instance**, never moving or reusing the
Signox address. It replaces the automatically assigned public IP; reconnect SSH to the
new address. Point your domain's **A record** to the Elastic IP. For the commands below,
set `DOMAIN` to the exact hostname you will use publicly. Ports 80 and 443 must be open
in the new instance's security group. Keep SSH limited to your own IP.

```bash
DOMAIN=your-domain.example
sudo install -d /var/www/pearl-acme
sed "s/YOUR_DOMAIN/$DOMAIN/g" /opt/pearl-railway/deploy/nginx-bootstrap.conf \
  | sudo tee /etc/nginx/sites-available/pearl-railway >/dev/null
sudo ln -s /etc/nginx/sites-available/pearl-railway /etc/nginx/sites-enabled/pearl-railway
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/pearl-acme -d "$DOMAIN" --cert-name "$DOMAIN"
```

Only after the certificate succeeds, enable the HTTPS configuration and set Nginx
to reload after successful renewals:

```bash
sed "s/YOUR_DOMAIN/$DOMAIN/g" /opt/pearl-railway/deploy/nginx-https.conf \
  | sudo tee /etc/nginx/sites-available/pearl-railway >/dev/null
sudo nginx -t && sudo systemctl reload nginx
sudo install -d /etc/letsencrypt/renewal-hooks/deploy
printf '#!/bin/sh\nsystemctl reload nginx\n' \
  | sudo tee /etc/letsencrypt/renewal-hooks/deploy/pearl-reload-nginx >/dev/null
sudo chmod 755 /etc/letsencrypt/renewal-hooks/deploy/pearl-reload-nginx
sudo certbot renew --dry-run
```

Open the HTTPS site, verify the existing photo, then upload a test photo. Confirm it
appears in another browser and under `photos/` in S3. Delete that test photo and
confirm it disappears from the gallery and bucket.

## Staff accounts

Open `/admin` and sign in as `superadmin` with the `PHOTO_UPLOAD_PASSWORD` value. The
super admin can create admins and users there and change their own password. The super
admin changes admins' passwords and admins change users' passwords; neither admins nor
users can change their own. Accounts,
approval requests, and the catalogue download password are stored in `access.json` in
the same bucket, with unapproved photos under `photos/pending/`.

Visitors cannot download catalogues until an admin sets a password under
**Download Password**. To recover a forgotten super admin password, set a new
`PHOTO_UPLOAD_PASSWORD` in `/etc/pearl-railway.env` and restart the service.

## Videos

Admins set the maximum video size (1–500 MB, default 50 MB) on the **Photos & Videos**
tab. On an existing server, raise `client_max_body_size` in
`/etc/nginx/sites-available/pearl-railway` to `510m` and reload Nginx before using
videos larger than 40 MB.

## Local tests (no AWS account required)

From the project directory on Windows:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
