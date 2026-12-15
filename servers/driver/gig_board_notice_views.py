"""Driver API for the Telangana Welfare Board notice (servers/driver/gig_board_notice.py).

    GET  /driver/gig-board-notice/?lang=te    the current notice and whether this driver must still accept it
    POST /driver/gig-board-notice/            {"version", "language", "accept": true}
"""

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes

from base.client_ip import client_ip
from base.utils import error_response, success_response

from . import gig_board_notice as gbn
from .permissions import IsDriver


def _language(request, driver):
    asked = str(request.query_params.get('lang') or '').strip().lower()
    if asked in gbn.LANGUAGES:
        return asked
    pref = getattr(getattr(driver.user_id, 'preference', None), 'preferred_language', None)
    return pref if pref in gbn.LANGUAGES else 'en'


def _bad(code, message, field, http=status.HTTP_400_BAD_REQUEST):
    return error_response(code=code, message=message, field=field, issue=message, status=http)


@api_view(['GET', 'POST'])
@permission_classes([IsDriver])
def gig_board_notice(request):
    driver = request.user.driver
    if request.method == 'GET':
        return success_response(gbn.state(driver, _language(request, driver)), status.HTTP_200_OK)
    if request.data.get('accept') is not True:
        return _bad('ACCEPT_REQUIRED', 'Tick the box to confirm you have read the notice.', 'accept')
    language = str(request.data.get('language') or '').strip().lower()
    if language not in gbn.reviewed_languages():
        return _bad('INVALID_LANGUAGE', 'Accept the notice in a language it is shown in.', 'language')
    if request.data.get('version') != gbn.VERSION:
        return _bad('NOTICE_VERSION_CHANGED', 'The notice has changed. Read the new version.', 'version',
                    status.HTTP_409_CONFLICT)
    gbn.accept(driver, language=language, app_version=request.META.get('HTTP_X_APP_VERSION', ''),
               ip_address=client_ip(request))
    return success_response(gbn.state(driver, language), status.HTTP_200_OK)
