"""List, or remove, the LINE Rich Menus left by the old invoice-bot (spec §10 Phase 3).

    .venv/bin/python scripts/line_rich_menu.py            # list only
    .venv/bin/python scripts/line_rich_menu.py --delete   # unset the default menu and delete all menus

Reads LINE_CHANNEL_ACCESS_TOKEN from the environment; never prints it.
"""

from __future__ import annotations

import sys

from linebot.v3.messaging import ApiClient, Configuration, MessagingApi
from linebot.v3.messaging.exceptions import ApiException

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from ledger.config import get_settings


def main() -> int:
    token = get_settings().line_channel_access_token
    if not token:
        print("LINE_CHANNEL_ACCESS_TOKEN 未設定", file=sys.stderr)
        return 1
    with ApiClient(Configuration(access_token=token)) as client:
        api = MessagingApi(client)
        menus = api.get_rich_menu_list().richmenus
        try:
            default = api.get_default_rich_menu_id().rich_menu_id
        except ApiException as exc:
            if exc.status != 404:
                raise RuntimeError(f"LINE API HTTP {exc.status}") from None
            default = None
        print(f"Rich Menu {len(menus)} 個；預設：{default or '無'}")
        for m in menus:
            print(f"  {m.rich_menu_id}  {m.name}  {m.size.width}x{m.size.height}  chatBarText={m.chat_bar_text}")
        if "--delete" not in sys.argv:
            return 0
        if default:
            api.cancel_default_rich_menu()
            print("已取消預設 Rich Menu")
        for m in menus:
            api.delete_rich_menu(m.rich_menu_id)
            print(f"已刪除 {m.rich_menu_id}")
        left = api.get_rich_menu_list().richmenus
        print(f"剩餘 {len(left)} 個")
    return 0


if __name__ == "__main__":
    sys.exit(main())
