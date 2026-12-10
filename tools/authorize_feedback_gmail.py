"""Run locally on the mailbox owner's computer. Do not deploy or print OAuth tokens."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

MAILBOX = "wakemateok@gmail.com"
SCOPE = "https://www.googleapis.com/auth/gmail.send"


def main():
    from google_auth_oauthlib.flow import InstalledAppFlow

    parser = argparse.ArgumentParser(description="Authorize WakeMate feedback email (send only).")
    parser.add_argument("desktop_client", type=Path, help="Downloaded Google Desktop OAuth client JSON")
    args = parser.parse_args()
    config = json.loads(args.desktop_client.read_text(encoding="utf-8-sig"))
    client = config.get("installed", {})
    if (not client.get("client_id", "").endswith(".apps.googleusercontent.com")
            or not client.get("client_secret")
            or client.get("token_uri") != "https://oauth2.googleapis.com/token"
            or client.get("auth_uri") not in {"https://accounts.google.com/o/oauth2/auth",
                                              "https://accounts.google.com/o/oauth2/v2/auth"}):
        parser.error("Choose the Desktop client JSON downloaded from Google Cloud.")
    flow = InstalledAppFlow.from_client_config(
        {"installed": client}, scopes=[SCOPE], autogenerate_code_verifier=True)
    print("Choose wakemateok@gmail.com in the browser. Allow sending only. Do not share credentials.")
    credentials = flow.run_local_server(
        host="127.0.0.1", port=0, timeout_seconds=300,
        authorization_prompt_message="Complete consent in the browser on this computer.",
        success_message="You may close this tab and return to PowerShell.",
        access_type="offline", prompt="select_account consent", login_hint=MAILBOX,
        include_granted_scopes="false")
    if not credentials.refresh_token or (
        credentials.granted_scopes and set(credentials.granted_scopes) != {SCOPE}
    ):
        sys.exit("No send-only offline grant. Check the client and consent settings.")
    private_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WakeMate" / "feedback-setup"
    private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = Path(tempfile.mkdtemp(dir=private_dir)) / "wakemate-feedback-gmail.json"
    with target.open("x", encoding="utf-8") as out:
        json.dump({"client_id": client["client_id"], "client_secret": client["client_secret"],
                   "refresh_token": credentials.refresh_token}, out)
    print("For Render only: paste the contents into FEEDBACK_GMAIL_OAUTH_JSON. File:", target)
    print("Keep this file private. Never send it in chat, attach it to feedback, or commit it.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # OAuth exceptions may contain provider responses. Do not print those.
        sys.exit(f"Authorization did not complete ({type(exc).__name__}). No token was printed.")
