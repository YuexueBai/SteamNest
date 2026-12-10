"""未登录公开浏览游戏目录与服务账号余额（不主动查询好友状态）的契约测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.games import eligibility as gift_eligibility
from app import main
from app.integrations.steam import accounts as service_accounts
from app.integrations.steam import store_cache as steam_store_cache
from app.core.dependencies import get_optional_user, user_auth_service
from app.core.domain_types import GiftEligibilityReason, WalletBalanceStatus
from app.core.models import Base, User
from app.routers import steam_friends, steam_games
from app.core.schemas import SteamStoreResolveIn


def _fake_account(steam_id: str = "76561199000000001") -> service_accounts.ServiceAccount:
    return service_accounts.ServiceAccount(
        steam_id=steam_id,
        nickname="SvcBalanceTest",
        cookie="sessionid=sid; steamLoginSecure=76561199000000001||tok",
        cookie_items=(),
        api_key=None,
    )


def _ready_balance() -> dict:
    return {
        "balance_status": WalletBalanceStatus.READY.value,
        "balance_cents": 88800,
        "balance_currency": "CNY",
        "balance_formatted": "¥888.00",
        "balance_error": None,
    }


class PublicGameBrowsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_public_game_browse_endpoints_have_no_required_security_in_openapi(self) -> None:
        paths = main.app.openapi()["paths"]
        public_ops = [
            ("get", "/steam/games/featured"),
            ("get", "/steam/games"),
            ("get", "/steam/games/{app_id}/options"),
            ("post", "/steam/games/resolve"),
            ("get", "/steam/games/{app_id}"),
        ]
        for method, path in public_ops:
            op = paths[path][method]
            self.assertNotIn(
                "security",
                op,
                f"{method.upper()} {path} should be publicly accessible without auth",
            )

        protected_ops = [
            ("post", "/steam/games/quote"),
            ("get", "/steam/gift-eligibility"),
            ("get", "/steam/orders"),
            ("post", "/steam/orders"),
        ]
        for method, path in protected_ops:
            op = paths[path][method]
            self.assertTrue(
                op.get("security"),
                f"{method.upper()} {path} must keep auth protection",
            )

    def test_anonymous_can_browse_featured_search_options_resolve_and_detail(self) -> None:
        account = _fake_account()
        sample_summary = [
            {
                "app_id": 1091500,
                "name": "Cyberpunk 2077",
                "image_url": "https://cdn.example.com/cp2077.jpg",
                "price": {
                    "currency": "CNY",
                    "initial_cents": 29800,
                    "final_cents": 14900,
                    "discount_percent": 50,
                    "initial_formatted": "¥298.00",
                    "final_formatted": "¥149.00",
                },
                "category": "featured",
            }
        ]
        sample_options = {
            "app_id": 1091500,
            "name": "Cyberpunk 2077",
            "header_image": "https://cdn.example.com/cp2077.jpg",
            "short_description": "Open-world RPG",
            "store_url": "https://store.steampowered.com/app/1091500/",
            "is_multi_option": False,
            "default_option_key": "package:1",
            "preselected_option_key": "package:1",
            "groups": {
                "editions": [
                    {
                        "option_key": "package:1",
                        "item_type": "package",
                        "option_kind": "game_edition",
                        "package_id": 1,
                        "name": "Cyberpunk 2077",
                        "price": sample_summary[0]["price"],
                        "is_giftable": True,
                    }
                ],
                "bundles": [],
                "dlcs": [],
            },
        }
        sample_detail = {
            "app_id": 1091500,
            "name": "Cyberpunk 2077",
            "type": "game",
            "is_free": False,
            "short_description": "Open-world RPG",
            "header_image": "https://cdn.example.com/cp2077.jpg",
            "price": sample_summary[0]["price"],
        }

        with (
            self.Session() as db,
            patch.object(service_accounts, "resolve_account", return_value=account),
            patch.object(service_accounts, "cached_wallet_balance", return_value=_ready_balance()),
            patch.object(steam_store_cache, "get_featured_games", return_value=sample_summary),
            patch.object(steam_store_cache, "get_store_search", return_value=sample_summary),
            patch.object(steam_store_cache, "get_store_page_options", return_value=sample_options),
            patch.object(steam_store_cache, "get_store_entity_options", return_value=sample_options),
            patch.object(steam_store_cache, "get_game_details", return_value=sample_detail),
        ):
            feat = steam_games.list_featured_games(provider_steam_id=None, _feature=None, db=db)
            self.assertEqual(feat.total, 1)
            self.assertTrue(feat.games[0].purchasable)

            searched = steam_games.list_games(
                query="Cyberpunk", provider_steam_id=None, _feature=None, db=db
            )
            self.assertEqual(searched.total, 1)

            opts = steam_games.get_game_options(
                1091500, provider_steam_id=None, _feature=None, db=db
            )
            self.assertEqual(opts.app_id, 1091500)

            resolved = steam_games.resolve_store_input(
                SteamStoreResolveIn(input="https://store.steampowered.com/app/1091500/"),
                _feature=None,
                db=db,
            )
            self.assertEqual(resolved.app_id, 1091500)

            detail = steam_games.get_game_detail(
                1091500, provider_steam_id=None, _feature=None, db=db
            )
            self.assertEqual(detail.app_id, 1091500)

    def test_anonymous_gift_providers_returns_balance_without_friend_lookup(self) -> None:
        account = _fake_account()
        with (
            self.Session() as db,
            patch.object(service_accounts, "list_accounts", return_value=[account]),
            patch.object(
                service_accounts,
                "resolve_service_profile",
                return_value={"personaname": "SvcBalanceTest", "avatar_url": None},
            ),
            patch.object(service_accounts, "cached_wallet_balance", return_value=_ready_balance()),
            patch.object(
                gift_eligibility,
                "check_service_gift_eligibility",
                side_effect=AssertionError("must not query friend eligibility when unauthenticated"),
            ) as mock_check,
        ):
            rows = steam_friends.list_gift_providers(current_user=None, db=db)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].steam_id, account.steam_id)
        self.assertEqual(rows[0].reason, GiftEligibilityReason.UNCHECKED)
        self.assertFalse(rows[0].eligible)
        self.assertIsNone(rows[0].friendship_days)
        self.assertIsNone(rows[0].error)
        self.assertEqual(rows[0].balance_status, WalletBalanceStatus.READY)
        self.assertEqual(rows[0].balance_formatted, "¥888.00")
        mock_check.assert_not_called()

    def test_unbound_logged_in_user_gift_providers_skips_friend_lookup(self) -> None:
        account = _fake_account()
        with self.Session() as db:
            user = User(username="pub_browse_unbound_u", password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)

            with (
                patch.object(service_accounts, "list_accounts", return_value=[account]),
                patch.object(
                    service_accounts,
                    "resolve_service_profile",
                    return_value={"personaname": "SvcBalanceTest", "avatar_url": None},
                ),
                patch.object(
                    service_accounts, "cached_wallet_balance", return_value=_ready_balance()
                ),
                patch.object(
                    gift_eligibility,
                    "check_service_gift_eligibility",
                    side_effect=AssertionError("must not query friend eligibility when unbound"),
                ) as mock_check,
            ):
                rows = steam_friends.list_gift_providers(current_user=user, db=db)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, GiftEligibilityReason.UNCHECKED)
        self.assertEqual(rows[0].balance_formatted, "¥888.00")
        mock_check.assert_not_called()

    def test_get_optional_user_allows_none_and_rejects_invalid_token(self) -> None:
        with self.Session() as db:
            self.assertIsNone(get_optional_user(credentials=None, db=db))

            with self.assertRaises(HTTPException) as ctx:
                get_optional_user(
                    credentials=HTTPAuthorizationCredentials(
                        scheme="Bearer", credentials="definitely-invalid-token"
                    ),
                    db=db,
                )
            self.assertEqual(ctx.exception.status_code, 401)

            user = User(username="pub_browse_valid_u", password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)
            token, _ = user_auth_service.issue_token(db, user.id)
            try:
                resolved = get_optional_user(
                    credentials=HTTPAuthorizationCredentials(
                        scheme="Bearer", credentials=token
                    ),
                    db=db,
                )
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertEqual(resolved.id, user.id)
            finally:
                user_auth_service.invalidate_owner(user.id)


if __name__ == "__main__":
    unittest.main()
