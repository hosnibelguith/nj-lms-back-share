"""Customer-present Flinks MFA recovery; never accept a caller-supplied LoginId."""
from uuid import UUID

import requests
from django.conf import settings

from accounts.models import GlobalSetting


def prepare_bank_recovery(connection):
    from .tasks import _flinks_headers, _is_flinks_security_challenge

    instance = GlobalSetting.get_value('FLINKS_INSTANCE', settings.FLINKS_INSTANCE)
    customer_id = GlobalSetting.get_value('FLINKS_CUSTOMER_ID', settings.FLINKS_CUSTOMER_ID)
    secret = GlobalSetting.get_value('FLINKS_SECRET_KEY_CA', settings.FLINKS_SECRET_KEY_CA)
    # Create a fresh session only when the customer clicks Continue. Old
    # RequestIds in legacy errors expire after eight minutes and cannot resume.
    response = requests.post(
        f'https://{instance}-api.private.fin.ag/v3/{customer_id}/BankingServices/Authorize',
        json={'LoginId': str(connection.login_id), 'MostRecentCached': False, 'Save': True},
        headers=_flinks_headers(secret),
        timeout=(5, 15),
    )
    if response.status_code == 200:
        return {'status': 'SYNCING'}
    if _is_flinks_security_challenge(response):
        try:
            request_id = str(UUID(str(response.json().get('RequestId'))))
        except (ValueError, TypeError, AttributeError):
            return {'status': 'RECONNECT'}
        return {'status': 'ACTION_REQUIRED', 'request_id': request_id, 'expires_in': 480}
    # Unsupported/expired sessions must have a usable standard Connect fallback.
    return {'status': 'RECONNECT'}
