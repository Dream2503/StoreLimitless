# VM deployment

Supported architecture:

Cloudflare Workers -> HTTPS Nginx on 129.203.8.72 -> 127.0.0.1:8000 FastAPI.

HOST=VM no longer starts cloudflared, a named tunnel, or Worker registry
registration. FastAPI binds only to loopback. The Worker preserves request bodies,
byte ranges, streaming responses, WebDAV methods, redirects, and no-store headers.

## Safe order

1. Commit and pull this change on the VM.
2. Run bash scripts/setup-vm.sh from the repository. It preserves an existing
   /etc/storelimitless/storelimitless.env, generates a 256-bit secret only on
   first setup, preserves SSH, allows 80/443, and does not allow 8000.
3. Obtain a certificate for the exact public IP/name. If the chosen ACME CA does
   not issue IP certificates, use a DNS name resolving to the VM and update the
   Worker origin plus Nginx server_name.
4. Install the systemd unit, enable it, and verify curl http://127.0.0.1:8000/health.
5. Deploy Workers with CLOUDFLARE_ORIGIN_SECRET equal to the env-file value.
   Do this only after the new backend is running.
6. Verify health, login, upload, full and Range download, WebDAV, and direct-origin
   rejection. Port 8000 should fail from another host.

The setup script cannot access Oracle Cloud security lists or SSH from this
repository. Those remain operator-run steps.
