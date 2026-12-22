"""Export local tg_reader.session as a Telethon StringSession for Railway/VPS env vars.

Make sure bot.py is NOT running locally before running this script.
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

load_dotenv()


def main() -> None:
    if not Path("tg_reader.session").exists():
        sys.exit("tg_reader.session not found in current directory.")
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    client = TelegramClient("tg_reader", api_id, api_hash)
    client.connect()
    try:
        if not client.is_user_authorized():
            sys.exit("tg_reader.session is not authorized yet.")
        session_str = StringSession.save(client.session)
        print("\nAdd this as TG_SESSION_STRING in Railway (keep it secret!):\n")
        print(session_str)
    finally:
        client.disconnect()


if __name__ == "__main__":
    main()
