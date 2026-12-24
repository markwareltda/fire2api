import hmac

from .access_key_service import AccessKeyService
from .settings import get_settings


class AuthService:
    @staticmethod
    def validate_admin_token(token: str | None) -> bool:
        if not isinstance(token, str) or not token:
            return False
        return hmac.compare_digest(token.encode(), get_settings().admin_api_key.encode())

    @staticmethod
    def authenticate_consumer(token: str | None, path: str) -> tuple[int | None, bool]:
        return AccessKeyService.authenticate_and_record(token, path)
