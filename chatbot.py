import argparse
import asyncio

from core import chat


def main():
    parser = argparse.ArgumentParser(
        description="Posts a preset chat message every 5 to 10 minutes, only while the streamer is live."
    )
    parser.add_argument("--channel", help="Streamer URL or name (overrides [chat] channel in config.ini)")
    parser.add_argument("--messages", help="Messages separated by | (overrides config.ini)")
    parser.add_argument("--min", type=float, dest="min_minutes", help="Minimum minutes between messages")
    parser.add_argument("--max", type=float, dest="max_minutes", help="Maximum minutes between messages")
    args = parser.parse_args()

    # Command line values override config.ini for this run only.
    if any([args.channel, args.messages, args.min_minutes, args.max_minutes]):
        from core import tl
        cfg = tl.get_config()
        if "chat" not in cfg:
            cfg["chat"] = {}
        if args.channel:
            cfg["chat"]["channel"] = args.channel
        if args.messages:
            cfg["chat"]["messages"] = args.messages
        if args.min_minutes:
            cfg["chat"]["min_minutes"] = str(args.min_minutes)
        if args.max_minutes:
            cfg["chat"]["max_minutes"] = str(args.max_minutes)
        tl.save_config(cfg)

    try:
        asyncio.run(chat.chat_loop(log=lambda m: print(m, flush=True)))
    except KeyboardInterrupt:
        print("Chat bot stopped.")


if __name__ == "__main__":
    main()
