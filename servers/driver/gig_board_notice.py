"""The notice a Telangana driver reads about sharing their details with the Welfare Board (Act 21 of 2026 s. 10).
Sharing is a statutory duty, so the export does not wait for it (GIG_EXPORT_REQUIRE_NOTICE); the notice tells
the driver what goes and records that they read it. Contract: docs/telangana-gig-worker-export.md."""

from django.conf import settings
from django.db import IntegrityError, transaction

#: Bump on any change of wording: every in-scope driver is then asked again.
VERSION = 'tg-board-2026-12-v1'
LANGUAGES = ('en', 'hi', 'te')
REQUIREMENT_KEY = 'gig_board_notice'

#: {months} is TELANGANA_EXPORT_RETENTION_MONTHS. hi and te are DRAFTS for native review: they are served
#: only once listed in GIG_BOARD_NOTICE_REVIEWED_LANGUAGES; until then those drivers read English.
TEXTS = {
    'en': {
        'title': 'Sharing your details with the Telangana Gig Workers Welfare Board',
        'paragraphs': [
            'The Telangana Platform Based Gig Workers (Registration, Social Security and Welfare) Act, 2026 '
            'requires every platform to share the details of the gig workers who work through it in Telangana '
            'with the Telangana Platform Based Gig Workers Welfare Board, so that you can be registered and '
            'receive welfare benefits.',
            'Because you drive with SaaradhiGo in Telangana, we share: your name, gender, date of birth, mobile '
            'number and email; the last 4 digits of your Aadhaar and of your bank account, and your bank\'s IFSC; '
            'your operating city; the days and hours you were online; when you joined; and whether you are active.',
            'We send this to the Board every week and every quarter through the Board\'s official channel. The law '
            'requires this sharing, so it continues while you drive in Telangana; we tell you so that you know '
            'what is shared and why.',
            'We keep each file we send for {months} months in encrypted storage that only authorised staff can '
            'open. If you delete your account, files already sent to the Board are not changed, because they are '
            'a legal record; they are deleted when that period ends.',
            'If something in your details is wrong, or you have a question, contact SaaradhiGo support from the app.',
        ],
        'accept_label': 'I have read this notice',
    },
    'hi': {
        'title': 'तेलंगाना गिग वर्कर्स कल्याण बोर्ड के साथ आपकी जानकारी साझा करना',
        'paragraphs': [
            'तेलंगाना प्लेटफ़ॉर्म आधारित गिग वर्कर्स (पंजीकरण, सामाजिक सुरक्षा और कल्याण) अधिनियम, 2026 के अनुसार हर '
            'प्लेटफ़ॉर्म को तेलंगाना में उसके माध्यम से काम करने वाले गिग वर्कर्स की जानकारी तेलंगाना प्लेटफ़ॉर्म आधारित '
            'गिग वर्कर्स कल्याण बोर्ड के साथ साझा करनी होती है, ताकि आपका पंजीकरण हो सके और आपको कल्याण लाभ मिल सकें।',
            'आप तेलंगाना में SaaradhiGo के साथ गाड़ी चलाते हैं, इसलिए हम साझा करते हैं: आपका नाम, लिंग, जन्म तिथि, मोबाइल '
            'नंबर और ईमेल; आपके आधार और बैंक खाते के अंतिम 4 अंक, और आपके बैंक का IFSC; आपका कार्य-शहर; आप किन दिनों '
            'और कितने घंटे ऑनलाइन रहे; आप कब जुड़े; और आप सक्रिय हैं या नहीं।',
            'हम यह जानकारी हर सप्ताह और हर तिमाही बोर्ड के आधिकारिक माध्यम से भेजते हैं। कानून के अनुसार यह साझा करना '
            'ज़रूरी है, इसलिए जब तक आप तेलंगाना में गाड़ी चलाते हैं, यह जारी रहता है; हम आपको बता रहे हैं ताकि आप जानें '
            'कि क्या साझा होता है और क्यों।',
            'हम भेजी गई हर फ़ाइल को {months} महीने तक एन्क्रिप्टेड स्टोरेज में रखते हैं, जिसे केवल अधिकृत कर्मचारी खोल '
            'सकते हैं। यदि आप अपना खाता हटाते हैं, तो बोर्ड को पहले भेजी गई फ़ाइलें नहीं बदली जातीं, क्योंकि वे कानूनी '
            'रिकॉर्ड हैं; वह अवधि पूरी होने पर उन्हें हटा दिया जाता है।',
            'यदि आपकी जानकारी में कुछ गलत है या आपका कोई प्रश्न है, तो ऐप से SaaradhiGo सहायता से संपर्क करें।',
        ],
        'accept_label': 'मैंने यह सूचना पढ़ ली है',
    },
    'te': {
        'title': 'తెలంగాణ గిగ్ వర్కర్ల సంక్షేమ బోర్డుతో మీ వివరాలను పంచుకోవడం',
        'paragraphs': [
            'తెలంగాణ ప్లాట్‌ఫామ్ ఆధారిత గిగ్ వర్కర్ల (నమోదు, సామాజిక భద్రత మరియు సంక్షేమం) చట్టం, 2026 ప్రకారం, ప్రతి '
            'ప్లాట్‌ఫామ్ తెలంగాణలో తన ద్వారా పని చేసే గిగ్ వర్కర్ల వివరాలను తెలంగాణ ప్లాట్‌ఫామ్ ఆధారిత గిగ్ వర్కర్ల '
            'సంక్షేమ బోర్డుతో పంచుకోవాలి, తద్వారా మీరు నమోదు కావచ్చు మరియు సంక్షేమ ప్రయోజనాలు పొందవచ్చు.',
            'మీరు తెలంగాణలో SaaradhiGo తో డ్రైవ్ చేస్తున్నందున, మేము ఇవి పంచుకుంటాము: మీ పేరు, లింగం, పుట్టిన తేదీ, '
            'మొబైల్ నంబర్ మరియు ఇమెయిల్; మీ ఆధార్ మరియు బ్యాంక్ ఖాతా చివరి 4 అంకెలు, మీ బ్యాంక్ IFSC; మీరు పని చేసే '
            'నగరం; మీరు ఆన్‌లైన్‌లో ఉన్న రోజులు మరియు గంటలు; మీరు ఎప్పుడు చేరారు; మరియు మీరు చురుకుగా ఉన్నారా అనేది.',
            'మేము ఈ వివరాలను ప్రతి వారం మరియు ప్రతి త్రైమాసికం బోర్డు అధికారిక మార్గం ద్వారా పంపుతాము. చట్టం ప్రకారం ఇది '
            'తప్పనిసరి, కాబట్టి మీరు తెలంగాణలో డ్రైవ్ చేసినంత కాలం ఇది కొనసాగుతుంది; ఏమి పంచుకుంటామో, ఎందుకో మీకు '
            'తెలియాలని మేము ఇది చెబుతున్నాము.',
            'మేము పంపిన ప్రతి ఫైల్‌ను {months} నెలల పాటు ఎన్‌క్రిప్ట్ చేసిన నిల్వలో ఉంచుతాము, దానిని అధీకృత సిబ్బంది మాత్రమే '
            'తెరవగలరు. మీరు మీ ఖాతాను తొలగిస్తే, బోర్డుకు ఇప్పటికే పంపిన ఫైళ్లు మారవు, ఎందుకంటే అవి చట్టపరమైన రికార్డు; ఆ '
            'కాలం ముగిసినప్పుడు అవి తొలగించబడతాయి.',
            'మీ వివరాలలో ఏదైనా తప్పు ఉంటే లేదా మీకు ప్రశ్న ఉంటే, యాప్ నుండి SaaradhiGo సహాయాన్ని సంప్రదించండి.',
        ],
        'accept_label': 'నేను ఈ నోటీసును చదివాను',
    },
}


def reviewed_languages():
    return [lang for lang in getattr(settings, 'GIG_BOARD_NOTICE_REVIEWED_LANGUAGES', ['en']) if lang in TEXTS]


def required_for(driver):
    from .gig_export import in_scope

    return in_scope(getattr(driver, 'home_city', None))


def acceptance(driver):
    """This driver's acceptance of the current version, or None."""
    from .models import GigBoardNoticeAcceptance

    return GigBoardNoticeAcceptance.objects.filter(driver=driver, version=VERSION).first()


def accepted_driver_ids():
    from .models import GigBoardNoticeAcceptance

    return set(GigBoardNoticeAcceptance.objects.filter(version=VERSION).values_list('driver_id', flat=True))


def notice(language):
    """The current notice in `language` if reviewed, else in English."""
    served = language if language in reviewed_languages() else 'en'
    text = TEXTS[served]
    from .gig_export import retention_months

    months = retention_months()
    return {'version': VERSION, 'language': served, 'requested_language': language,
            'translation_pending': served != language, 'title': text['title'],
            'paragraphs': [p.format(months=months) for p in text['paragraphs']],
            'accept_label': text['accept_label']}


def state(driver, language):
    got = acceptance(driver)
    required = required_for(driver)
    return {'required': required, 'pending': required and got is None, **notice(language),
            'accepted': None if got is None else {'version': got.version, 'language': got.language,
                                                  'accepted_at': got.accepted_at.isoformat()}}


def accept(driver, *, language, app_version='', ip_address=None):
    """Record acceptance of the current version once; a repeat keeps the first record."""
    from .models import GigBoardNoticeAcceptance

    try:
        with transaction.atomic():
            GigBoardNoticeAcceptance.objects.get_or_create(
                driver=driver, version=VERSION,
                defaults={'language': language, 'app_version': (app_version or '')[:40], 'ip_address': ip_address})
    except IntegrityError:
        pass        # a double tap raced us: the first record stands
