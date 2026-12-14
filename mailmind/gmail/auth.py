"""OAuth for Gmail. Run once:  python -m mailmind.gmail.auth

Scopes: gmail.readonly (read mail) + gmail.compose (create DRAFTS). Heads-up: Google describes gmail.compose as "create drafts and
send", because it is the narrowest scope that allows drafts. MailMind has no code path that sends (a test enforces it), but the
token itself technically could; revoke it any time at https://myaccount.google.com/permissions."""
from __future__ import annotations

from pathlib import Path

from ..settings import Settings, get_settings

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"]


def has_required_scopes(creds) -> bool:
    return set(SCOPES) <= set(getattr(creds, "scopes", None) or [])


def load_credentials(settings: Settings):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    token, secrets = Path(settings.gmail_token_path), Path(settings.gmail_credentials_path)
    # NOTE: do NOT pass SCOPES here. google-auth would then report the scopes we *asked for* as if the token had them, hiding
    # the fact that an old read-only token lacks gmail.compose. Without the argument, creds.scopes are the ones actually granted.
    creds = Credentials.from_authorized_user_file(str(token)) if token.exists() else None
    if creds and not has_required_scopes(creds):
        creds = None  # token from an older version (read-only): ask for consent again instead of failing later with HTTP 403
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        if not secrets.exists():
            raise FileNotFoundError(f"Missing {secrets}. Download an OAuth 'Desktop app' client from Google Cloud Console.")
        creds = InstalledAppFlow.from_client_secrets_file(str(secrets), SCOPES).run_local_server(port=0)
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(creds.to_json())
    return creds


def build_gmail_api(settings: Settings):
    from googleapiclient.discovery import build

    from .api import GoogleGmailApi

    service = build("gmail", "v1", credentials=load_credentials(settings), cache_discovery=False)
    return GoogleGmailApi(service, settings.gmail_account)


if __name__ == "__main__":
    api = build_gmail_api(get_settings())
    p = api.get_profile()
    print(f"Authorized as {p['emailAddress']} (current historyId {p['historyId']}). Token saved.")
