"""One-time re-consent: add gmail.readonly to existing scopes.

Usage on VM (inside mcp-server container):
  python scripts/reauth_gmail_readonly.py url        -> prints consent URL
  python scripts/reauth_gmail_readonly.py code CODE  -> exchanges, writes token.json
Backs up old token.json to token.json.bak first.
"""
import pathlib
import shutil
import sys

from google_auth_oauthlib.flow import Flow

SCOPES = [
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
]
REDIRECT = "http://localhost:8080/"

def make_flow():
    return Flow.from_client_secrets_file(
        "credentials.json", scopes=SCOPES, redirect_uri=REDIRECT)

if sys.argv[1] == "url":
    flow = make_flow()
    url, _ = flow.authorization_url(
        access_type="offline", prompt="consent")
    pathlib.Path(".oauth_verifier").write_text(flow.code_verifier)
    print(url)
elif sys.argv[1] == "code":
    flow = make_flow()
    flow.code_verifier = pathlib.Path(".oauth_verifier").read_text().strip()
    flow.fetch_token(code=sys.argv[2])
    shutil.copy("token.json", "token.json.bak")
    with open("token.json", "w") as f:
        f.write(flow.credentials.to_json())
    print("token.json updated, scopes:", flow.credentials.scopes)
