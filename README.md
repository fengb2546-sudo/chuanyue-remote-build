# Chuanyue Remote Build Pipeline

Sanitized public CI build repository for Chuanyue Remote (based on RustDesk 1.5.3).

- Contains only branding scripts, icons, installer templates, and GitHub Actions workflows.
- Contains **no** server deployment files, **no** nginx configs, **no** private network configs, and **no** secrets/keys.
- All runtime endpoints, public keys, LAN rules, and Android signing credentials are supplied strictly via GitHub Actions Secrets:
  - `CHUANYUE_SERVER_HOST`
  - `CHUANYUE_LEGACY_HOSTS`
  - `CHUANYUE_OFFICE_VIP`
  - `CHUANYUE_LAN_CIDRS`
  - `CHUANYUE_PUB_KEY`
  - `ANDROID_KEYSTORE_BASE64`
  - `ANDROID_KEYSTORE_PASSWORD`
  - `ANDROID_KEY_ALIAS`
