"""The notice a Telangana driver reads about sharing their details with the Welfare Board (Act 21 of 2026 s. 10).
Sharing is a statutory duty, so the export does not wait for it (GIG_EXPORT_REQUIRE_NOTICE); the notice tells
the driver what goes and records that they read it. Contract: docs/telangana-gig-worker-export.md."""

from django.conf import settings
from django.db import IntegrityError, transaction

#: Bump on any change of wording: every in-scope driver is then asked again.
VERSION = 'tg-board-2026-12-v2'
LANGUAGES = ('en', 'hi', 'te')
REQUIREMENT_KEY = 'gig_board_notice'

#: {months} is TELANGANA_EXPORT_RETENTION_MONTHS. hi and te are DRAFTS for native review: they are served
#: only once listed in GIG_BOARD_NOTICE_REVIEWED_LANGUAGES; until then those drivers read English.
TEXTS = {
    'en': {
        'title': 'Sharing your details with the Telangana Gig Workers Welfare Board',
        'paragraphs': [
            'The Telangana Platform-Based Gig Workers (Registration, Social Security and Welfare) Act, 2026 '
            'requires us to share the details of drivers who work in Telangana with the Telangana Gig Workers '
            'Welfare Board, so that you can be registered for welfare benefits.',
            'We share: your name, gender, date of birth, mobile number and email; your city and state; the last '
            'four digits of your Aadhaar and of your bank account, and your bank IFSC; the days and hours you were '
            'active; when you joined; your status (for example active or suspended); and our reference number '
            'for you.',
            'We send this every week and every quarter. The law requires it, so it continues while you drive in '
            'Telangana.',
            'We keep each file for {months} months in encrypted storage. A file is not changed after it is sent, '
            'even if you delete your account; it is deleted when that time ends.',
            'If something is wrong, or you have a question, contact SaaradhiGo support in the app.',
        ],
        'accept_label': 'I have read this notice',
    },
    'hi': {
        'title': 'तेलंगाना गिग वर्कर्स कल्याण बोर्ड के साथ आपकी जानकारी साझा करना',
        'paragraphs': [
            'तेलंगाना प्लेटफ़ॉर्म-आधारित गिग वर्कर्स (पंजीकरण, सामाजिक सुरक्षा और कल्याण) अधिनियम, 2026 के अनुसार हमें '
            'तेलंगाना में काम करने वाले ड्राइवरों की जानकारी तेलंगाना गिग वर्कर्स कल्याण बोर्ड के साथ साझा करनी होती है, '
            'ताकि आप कल्याण लाभों के लिए पंजीकृत हो सकें।',
            'हम साझा करते हैं: आपका नाम, लिंग, जन्म तिथि, मोबाइल नंबर और ईमेल; आपका शहर और राज्य; आपके आधार और बैंक '
            'खाते के अंतिम चार अंक, और आपके बैंक का IFSC; आप किन दिनों और कितने घंटे सक्रिय रहे; आप कब जुड़े; आपकी '
            'स्थिति (जैसे सक्रिय या निलंबित); और आपके लिए हमारा संदर्भ नंबर।',
            'हम यह हर सप्ताह और हर तिमाही भेजते हैं। कानून के अनुसार यह ज़रूरी है, इसलिए जब तक आप तेलंगाना में गाड़ी '
            'चलाते हैं, यह जारी रहता है।',
            'हम हर फ़ाइल को {months} महीने तक एन्क्रिप्टेड स्टोरेज में रखते हैं। भेजने के बाद फ़ाइल बदली नहीं जाती, भले '
            'ही आप अपना खाता हटा दें; यह समय पूरा होने पर उसे हटा दिया जाता है।',
            'यदि कुछ गलत है या आपका कोई प्रश्न है, तो ऐप में SaaradhiGo सहायता से संपर्क करें।',
        ],
        'accept_label': 'मैंने यह सूचना पढ़ ली है',
    },
    'te': {
        'title': 'తెలంగాణ గిగ్ వర్కర్ల సంక్షేమ బోర్డుతో మీ వివరాలను పంచుకోవడం',
        'paragraphs': [
            'తెలంగాణ ప్లాట్‌ఫామ్ ఆధారిత గిగ్ వర్కర్ల (నమోదు, సామాజిక భద్రత మరియు సంక్షేమం) చట్టం, 2026 ప్రకారం, '
            'తెలంగాణలో పని చేసే డ్రైవర్ల వివరాలను మేము తెలంగాణ గిగ్ వర్కర్ల సంక్షేమ బోర్డుతో పంచుకోవాలి, తద్వారా మీరు '
            'సంక్షేమ ప్రయోజనాల కోసం నమోదు కావచ్చు.',
            'మేము పంచుకునేవి: మీ పేరు, లింగం, పుట్టిన తేదీ, మొబైల్ నంబర్ మరియు ఇమెయిల్; మీ నగరం మరియు రాష్ట్రం; మీ '
            'ఆధార్ మరియు బ్యాంక్ ఖాతా చివరి నాలుగు అంకెలు, మీ బ్యాంక్ IFSC; మీరు చురుకుగా ఉన్న రోజులు మరియు గంటలు; '
            'మీరు ఎప్పుడు చేరారు; మీ స్థితి (ఉదాహరణకు చురుకుగా లేదా నిలిపివేయబడింది); మరియు మీ కోసం మా రిఫరెన్స్ నంబర్.',
            'మేము దీనిని ప్రతి వారం మరియు ప్రతి త్రైమాసికం పంపుతాము. చట్టం ప్రకారం ఇది తప్పనిసరి, కాబట్టి మీరు '
            'తెలంగాణలో డ్రైవ్ చేసినంత కాలం ఇది కొనసాగుతుంది.',
            'మేము ప్రతి ఫైల్‌ను {months} నెలల పాటు ఎన్‌క్రిప్ట్ చేసిన నిల్వలో ఉంచుతాము. పంపిన తర్వాత ఫైల్ మార్చబడదు, '
            'మీరు మీ ఖాతాను తొలగించినా కూడా; ఆ సమయం ముగిసినప్పుడు అది తొలగించబడుతుంది.',
            'ఏదైనా తప్పు ఉంటే లేదా మీకు ప్రశ్న ఉంటే, యాప్‌లో SaaradhiGo సహాయాన్ని సంప్రదించండి.',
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
