"""Example StoreLimitless local settings.

Copy this file to env.py and fill in your private values. env.py is Git-ignored.
"""

# Required for the existing Cloudflare CDN Worker registration authentication.
SECRET_KEY = "replace-with-a-long-random-secret"

# CLOUD mode uses anonymous, randomly generated *.trycloudflare.com Quick Tunnels.
# No account tunnel token or custom backend hostname is required.
