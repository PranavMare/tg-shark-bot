import asyncio
import json
import os
from pathlib import Path
from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
CHANNEL_ID = os.getenv("TG_CHANNEL_ID", "").strip()

TARGET_IMAGE_COUNT = 100
OUT_DIR = Path("dataset")
IMG_DIR = OUT_DIR / "images"


async def main():
    async with TelegramClient("tg_reader", API_ID, API_HASH) as client:
        # Run 1 (TG_CHANNEL_ID blank): list joined channels/groups and cache peers
        if not CHANNEL_ID:
            print("Joined channels / groups:")
            async for dialog in client.iter_dialogs():
                if dialog.is_channel or dialog.is_group:
                    print(f"  {dialog.id:<16} | {dialog.name}")
            print("\nPaste the target channel ID into TG_CHANNEL_ID in .env and re-run.")
            return

        entity = await client.get_entity(int(CHANNEL_ID))
        IMG_DIR.mkdir(parents=True, exist_ok=True)

        records = []
        async for msg in client.iter_messages(entity, limit=400):
            if not msg.photo:
                continue
            out_path = IMG_DIR / f"msg_{msg.id}.jpg"
            if not out_path.exists():
                await msg.download_media(file=str(out_path))
                await asyncio.sleep(0.25)  # gentle pacing
            records.append({
                "message_id": msg.id,
                "date": msg.date.isoformat() if msg.date else None,
                "reply_to_msg_id": msg.reply_to_msg_id,
                "caption": (msg.text or "").strip(),
                "image_path": str(out_path),
            })
            if len(records) >= TARGET_IMAGE_COUNT:
                break

        records.reverse()  # oldest -> newest
        manifest_path = OUT_DIR / "manifest.json"
        manifest_path.write_text(
            json.dumps(records, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"Saved {len(records)} image posts to {manifest_path}")


if __name__ == "__main__":
    asyncio.run(main())
