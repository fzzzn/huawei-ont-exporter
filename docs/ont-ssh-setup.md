# Enabling Telnet and SSH on a Huawei ONT

Tested on a Huawei HG8145V5 (`15AD.A`, `V5R019C10S385`, `COMMON` profile). Huawei ONTs allow only **one active CLI session (Telnet or SSH) at a time**, so exit any interactive session (`quit`) before letting the exporter poll.

## Common default credentials (`COMMON` builds)

| Surface | Username | Common default password | Notes |
| --- | --- | --- | --- |
| Telnet / SSH CLI | `root` | `adminHW` | `telecomadmin` is usually disabled on Telnet (V5R019+); ISPs may override defaults |
| Web UI (Superadmin) | `telecomadmin` | `admintelecom` | Required for **Security -> Precise Device Access Control** and **System Management** |
| Web UI (Basic user) | `root` or `admin` | `adminHW` or `admin` | Basic view only (no access control menus); some ISP builds use the device sticker password or restrict `root` to CLI |

## 1. Connect via Telnet and check SSH status

1. Open a Telnet session from your LAN or management host:

   ```bash
   telnet 192.168.100.1
   ```

   Log in as `root` (default `adminHW` on `COMMON` builds) and switch to superuser mode:

   ```text
   su
   ```

   *(If Telnet times out or is refused, enable LAN Telnet first in the ONT Web UI under **Security -> Precise Device Access Control** or **System Tools -> ONT Access Control Configuration**.)*

   Note: on `V5R019C10S385`, the `shell` subshell (`WAP(Dopra Linux) #`) is locked to `exit` and `getcustominfo.sh`. Run diagnostic commands directly from `SU_WAP>`.

2. Check firmware details, listening ports, firewall rules, and SSH settings at `SU_WAP>`:

   ```text
   display version
   netstat -na
   display aclservicesrule
   display ssh-hostkey fingerprint
   display ssh authentication-type
   ```

   - Confirm `0.0.0.0:22` shows `LISTEN` in `netstat -na`.
   - `display aclservicesrule` usually shows `SSHLanEnable = 0`, meaning the ONT firewall silently drops port `22` until permitted in the Web UI.
   - If `display ssh-hostkey fingerprint` reports no host key, generate one with `make ssh hostkey`.
   - Confirm `display ssh authentication-type` is `mode 0` (password mode). If it is set to `mode 1` (password + public key), switch back for the exporter:

     ```text
     ssh authentication-type mode 0
     save data
     ```

## 2. Permit SSH (and close Telnet) in the Web UI

1. Log into `http://192.168.100.1` as `telecomadmin` (default password on `COMMON` builds: `admintelecom`).
2. Open **Security -> Precise Device Access Control** (on older layouts: **System Tools -> ONT Access Control Configuration**).
3. Create a **Permit** rule:
   - **Type**: `Application`
   - **Priority**: `1`
   - **Port Type**: `LAN`
   - **Port Name**: `All` (or the LAN port connected to your router/host)
   - **Source IP Address**: your management IP or subnet (e.g. `192.168.100.2 -- 192.168.100.254`)
   - **Application**: check `HTTP`, `SSH`, and optionally `ICMP` (leave `TELNET` unchecked once SSH is verified)
   - **Mode**: `Permit`
   - Click **Apply**.
4. Check **Enable precise device access control** at the top of the page and refresh the browser to verify HTTP access still works.
5. Verify port `22` is reachable:

   ```bash
   nc -zv -w 3 192.168.100.1 22
   ```

## 3. Change the default root password

Update the `root` password in **System Management -> Account Management**, or from `SU_WAP>`:

```text
set userpasswd root
save data
```

Huawei's password policy requires at least 6 characters (8+ recommended) combining at least two of uppercase letters, lowercase letters, digits, or symbols, and rejects usernames (`root`, `admin`, `telecomadmin`) and `toor`.

## 4. Test manual SSH access

Because Huawei V5 firmware uses 1024-bit `ssh-rsa` host keys and `diffie-hellman-group14-sha1`, modern OpenSSH clients (including Fedora/RHEL crypto policies) require legacy flags:

```bash
OPENSSL_ENABLE_SHA1_SIGNATURES=1 ssh \
  -o PubkeyAuthentication=no \
  -o HostKeyAlgorithms=ssh-rsa \
  -o PubkeyAcceptedAlgorithms=+ssh-rsa \
  -o KexAlgorithms=+diffie-hellman-group14-sha1 \
  -o RequiredRSASize=1024 \
  root@192.168.100.1
```

Optional `~/.ssh/config` block (place above any `Host *` block, since OpenSSH uses first-match-wins):

```sshconfig
Host ont
   HostName 192.168.100.1
   User root
   PubkeyAuthentication no
   HostKeyAlgorithms ssh-rsa
   PubkeyAcceptedAlgorithms +ssh-rsa
   KexAlgorithms +diffie-hellman-group14-sha1
   RequiredRSASize 1024
```

Connect with `OPENSSL_ENABLE_SHA1_SIGNATURES=1 ssh ont` (note: inside `WAP>` / `SU_WAP>`, use `Ctrl+H` if Backspace does not erase, and run `quit` when finished so the exporter is not blocked by the 1-session limit). Once SSH works, ensure `TELNET` is unchecked in **Security -> Precise Device Access Control** to close port `23`.

See [README.md](../README.md) for exporter setup and deployment.
