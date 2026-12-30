"""Example StoreLimitless local settings.

Copy this file to env.py and fill in your private values. env.py is Git-ignored.
"""

# Required for the existing Cloudflare CDN Worker registration authentication.
SECRET_KEY = "replace-with-a-long-random-secret"

# Required for HOST = "CLOUD". Create a remotely-managed Named Tunnel in
# Cloudflare Zero Trust, publish this hostname to http://localhost:8000,
# and paste the tunnel's token here. Never commit the real env.py.
CLOUDFLARE_TUNNEL_TOKEN = ""
CLOUDFLARE_API_PUBLIC_URL = "https://api.example.com"
