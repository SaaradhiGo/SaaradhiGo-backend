"""Every transactional email's words, per language. The repo has no .po catalogue, so a dict per
template, as base/sms_templates.py does. Hindi and Telugu need native review (docs/email-inventory.md);
console (staff) emails are English only, like the console. A missing string falls back to English."""

LANGUAGES = ('en', 'hi', 'te')

STRINGS = {
    '_common': {
        'en': {
            'hello': 'Hello,',
            'support': 'Questions? Contact {support}.',
            'support_app': 'Questions? Use Help in the {brand} app.',
            'support_reply': 'Questions? Reply to this email or use Help in the {brand} app.',
            'link_fallback': 'If the button does not work, open this link:',
            'method_upi': 'UPI ID',
            'method_bank': 'bank account',
        },
        'hi': {
            'hello': 'नमस्ते,',
            'support': 'कोई सवाल? {support} से संपर्क करें।',
            'support_app': 'कोई सवाल? {brand} ऐप में Help खोलें।',
            'support_reply': 'कोई सवाल? इस ईमेल का जवाब दें या {brand} ऐप में Help खोलें।',  # native review
            'link_fallback': 'अगर बटन काम न करे, तो यह लिंक खोलें:',
            'method_upi': 'UPI ID',
            'method_bank': 'बैंक खाते',
        },
        'te': {
            'hello': 'నమస్కారం,',
            'support': 'ప్రశ్నలు ఉన్నాయా? {support} ను సంప్రదించండి.',
            'support_app': 'ప్రశ్నలు ఉన్నాయా? {brand} యాప్‌లో Help తెరవండి.',
            'support_reply': 'ప్రశ్నలు ఉన్నాయా? ఈ ఇమెయిల్‌కు రిప్లై ఇవ్వండి లేదా {brand} యాప్‌లో Help తెరవండి.',  # native review
            'link_fallback': 'బటన్ పని చేయకపోతే, ఈ లింక్‌ను తెరవండి:',
            'method_upi': 'UPI ID',
            'method_bank': 'బ్యాంక్ ఖాతా',
        },
    },

    'auth.verify_email': {
        'en': {
            'subject': 'Confirm your email for {brand}',
            'title': 'Confirm your email',
            'intro': 'Confirm this email address for your {brand} account.',
            'button': 'Confirm email',
            'no_link': 'Use these values in the app to confirm:',
            'note': 'Until it is confirmed, this address cannot be used to reset your password.',
        },
        'hi': {
            'subject': '{brand} के लिए अपने ईमेल की पुष्टि करें',
            'title': 'अपने ईमेल की पुष्टि करें',
            'intro': 'अपने {brand} खाते के लिए इस ईमेल पते की पुष्टि करें।',
            'button': 'ईमेल की पुष्टि करें',
            'no_link': 'पुष्टि के लिए ऐप में ये मान डालें:',
            'note': 'पुष्टि होने तक इस पते से पासवर्ड रीसेट नहीं किया जा सकता।',
        },
        'te': {
            'subject': '{brand} కోసం మీ ఈమెయిల్‌ను నిర్ధారించండి',
            'title': 'మీ ఈమెయిల్‌ను నిర్ధారించండి',
            'intro': 'మీ {brand} ఖాతా కోసం ఈ ఈమెయిల్ చిరునామాను నిర్ధారించండి.',
            'button': 'ఈమెయిల్ నిర్ధారించండి',
            'no_link': 'నిర్ధారించడానికి యాప్‌లో ఈ విలువలను ఉపయోగించండి:',
            'note': 'నిర్ధారించే వరకు, ఈ చిరునామాతో పాస్‌వర్డ్ రీసెట్ చేయలేరు.',
        },
    },

    'auth.password_reset': {
        'en': {
            'subject': 'Reset your {brand} password',
            'title': 'Reset your password',
            'intro': 'Someone asked to reset the password for your {brand} account.',
            'button': 'Set a new password',
            'no_link': 'Use these values in the app to set a new password:',
            'expiry': 'The link expires in about {minutes} minutes and can be used once.',
            'ignore': 'If you did not ask for this, you can ignore this email: your password has not changed.',
        },
        'hi': {
            'subject': 'अपना {brand} पासवर्ड रीसेट करें',
            'title': 'अपना पासवर्ड रीसेट करें',
            'intro': 'किसी ने आपके {brand} खाते का पासवर्ड रीसेट करने का अनुरोध किया है।',
            'button': 'नया पासवर्ड सेट करें',
            'no_link': 'नया पासवर्ड सेट करने के लिए ऐप में ये मान डालें:',
            'expiry': 'यह लिंक लगभग {minutes} मिनट में समाप्त हो जाएगा और केवल एक बार इस्तेमाल हो सकता है।',
            'ignore': 'अगर आपने यह अनुरोध नहीं किया, तो इस ईमेल को अनदेखा करें: आपका पासवर्ड नहीं बदला है।',
        },
        'te': {
            'subject': 'మీ {brand} పాస్‌వర్డ్‌ను రీసెట్ చేయండి',
            'title': 'మీ పాస్‌వర్డ్‌ను రీసెట్ చేయండి',
            'intro': 'మీ {brand} ఖాతా పాస్‌వర్డ్‌ను రీసెట్ చేయమని ఎవరో అభ్యర్థించారు.',
            'button': 'కొత్త పాస్‌వర్డ్ సెట్ చేయండి',
            'no_link': 'కొత్త పాస్‌వర్డ్ సెట్ చేయడానికి యాప్‌లో ఈ విలువలను ఉపయోగించండి:',
            'expiry': 'ఈ లింక్ సుమారు {minutes} నిమిషాల్లో ముగుస్తుంది, ఒక్కసారి మాత్రమే ఉపయోగించవచ్చు.',
            'ignore': 'మీరు దీన్ని అభ్యర్థించకపోతే, ఈ ఈమెయిల్‌ను పట్టించుకోకండి: మీ పాస్‌వర్డ్ మారలేదు.',
        },
    },

    'auth.staff_invite': {
        'en': {
            'subject': 'Your {brand} account',
            'title': 'Your {brand} account',
            'intro': 'An account has been created for you on {brand} as {role}.',
            'invited_by': 'Invited by: {invited_by}',
            'button': 'Choose your password',
            'no_link': 'Use these values in the app to choose a password:',
            'note': 'This link can be used once.',
        },
    },

    'security.password_changed': {
        'en': {
            'subject': 'Your {brand} password was changed',
            'title': 'Your password was changed',
            'intro': 'The password for your {brand} account was changed on {when}.',
            'sessions': 'For your safety, your other signed-in sessions have been ended.',
            'not_you': 'If this was not you, reset your password now and contact support.',
        },
        'hi': {
            'subject': 'आपका {brand} पासवर्ड बदल दिया गया',
            'title': 'आपका पासवर्ड बदल दिया गया',
            'intro': 'आपके {brand} खाते का पासवर्ड {when} को बदला गया।',
            'sessions': 'आपकी सुरक्षा के लिए, आपके दूसरे साइन-इन सत्र बंद कर दिए गए हैं।',
            'not_you': 'अगर यह आपने नहीं किया, तो अभी अपना पासवर्ड रीसेट करें और सहायता से संपर्क करें।',
        },
        'te': {
            'subject': 'మీ {brand} పాస్‌వర్డ్ మార్చబడింది',
            'title': 'మీ పాస్‌వర్డ్ మార్చబడింది',
            'intro': 'మీ {brand} ఖాతా పాస్‌వర్డ్ {when}న మార్చబడింది.',
            'sessions': 'మీ భద్రత కోసం, మీ ఇతర సైన్-ఇన్ సెషన్‌లు ముగించబడ్డాయి.',
            'not_you': 'ఇది మీరు చేయకపోతే, వెంటనే మీ పాస్‌వర్డ్‌ను రీసెట్ చేసి, సపోర్ట్‌ను సంప్రదించండి.',
        },
    },

    'security.mfa_reset': {
        'en': {
            'subject': 'Two-step sign-in was reset on your {brand} account',
            'title': 'Your two-step sign-in was reset',
            'intro': 'An administrator reset the two-step sign-in on your {brand} console account on {when}.',
            'next': 'At your next sign-in, after your password, scan the new QR code with your '
                    'authenticator app. All your sessions have been ended.',
            'not_you': 'If you did not ask for this, contact your administrator or support straight away.',
        },
    },

    'driver.statement': {
        'en': {
            'subject': 'Your {brand} statement for {period}',
            'title': 'Your statement for {period}',
            'intro': 'Here is a summary of your earnings for {period}.',
            'earnings': 'Trip earnings',
            'tips': 'Tips',
            'fees': 'Platform fees',
            'paid_out': 'Paid out',
            'closing': 'Closing balance',
            'note': 'The full statement, with every trip and payout, is in the app under Earnings.',
        },
        'hi': {
            'subject': '{period} के लिए आपका {brand} स्टेटमेंट',
            'title': '{period} के लिए आपका स्टेटमेंट',
            'intro': '{period} की आपकी कमाई का सारांश यह है।',
            'earnings': 'ट्रिप से कमाई',
            'tips': 'टिप',
            'fees': 'प्लेटफ़ॉर्म शुल्क',
            'paid_out': 'भुगतान किया गया',
            'closing': 'अंतिम बैलेंस',
            'note': 'हर ट्रिप और भुगतान के साथ पूरा स्टेटमेंट ऐप में Earnings में है।',
        },
        'te': {
            'subject': '{period} కోసం మీ {brand} స్టేట్‌మెంట్',
            'title': '{period} కోసం మీ స్టేట్‌మెంట్',
            'intro': '{period}లో మీ సంపాదన సారాంశం ఇది.',
            'earnings': 'ట్రిప్ సంపాదన',
            'tips': 'టిప్స్',
            'fees': 'ప్లాట్‌ఫామ్ ఫీజులు',
            'paid_out': 'చెల్లించినది',
            'closing': 'ముగింపు బ్యాలెన్స్',
            'note': 'ప్రతి ట్రిప్, చెల్లింపుతో పూర్తి స్టేట్‌మెంట్ యాప్‌లో Earnings కింద ఉంది.',
        },
    },

    'payout.withdrawal_paid': {
        'en': {
            'subject': 'Your {brand} payout of {net} was paid',
            'title': 'Your payout was paid',
            'intro': 'We paid {net} to your {method} on {when}.',
            'amount': 'Withdrawal',
            'fee': 'Payout fee',
            'net': 'Paid to you',
            'note': 'Your bank can take up to one working day to show it.',
        },
        'hi': {
            'subject': 'आपका {net} का {brand} भुगतान हो गया',
            'title': 'आपका भुगतान हो गया',
            'intro': 'हमने {when} को आपके {method} में {net} भेज दिए।',
            'amount': 'निकासी',
            'fee': 'भुगतान शुल्क',
            'net': 'आपको भेजा गया',
            'note': 'आपके बैंक में दिखने में एक कामकाजी दिन तक लग सकता है।',
        },
        'te': {
            'subject': 'మీ {net} {brand} చెల్లింపు పూర్తయింది',
            'title': 'మీ చెల్లింపు పూర్తయింది',
            'intro': '{when}న మీ {method}కు {net} చెల్లించాము.',
            'amount': 'విత్‌డ్రాయల్',
            'fee': 'చెల్లింపు ఫీజు',
            'net': 'మీకు చెల్లించినది',
            'note': 'మీ బ్యాంక్‌లో కనిపించడానికి ఒక పని దినం వరకు పట్టవచ్చు.',
        },
    },

    'payout.withdrawal_failed': {
        'en': {
            'subject': 'Your {brand} payout of {amount} did not go through',
            'title': 'Your payout did not go through',
            'intro': 'We could not complete your payout of {amount} on {when}.',
            'next': 'Check your payout details in the app. The app shows this payout and your wallet balance.',
        },
        'hi': {
            'subject': 'आपका {amount} का {brand} भुगतान पूरा नहीं हुआ',
            'title': 'आपका भुगतान पूरा नहीं हुआ',
            'intro': 'हम {when} को आपका {amount} का भुगतान पूरा नहीं कर सके।',
            'next': 'ऐप में अपनी भुगतान जानकारी जाँचें। ऐप में यह भुगतान और आपका वॉलेट बैलेंस दिखता है।',
        },
        'te': {
            'subject': 'మీ {amount} {brand} చెల్లింపు పూర్తి కాలేదు',
            'title': 'మీ చెల్లింపు పూర్తి కాలేదు',
            'intro': '{when}న మీ {amount} చెల్లింపును పూర్తి చేయలేకపోయాము.',
            'next': 'యాప్‌లో మీ చెల్లింపు వివరాలను తనిఖీ చేయండి. యాప్‌లో ఈ చెల్లింపు, మీ వాలెట్ బ్యాలెన్స్ కనిపిస్తాయి.',
        },
    },

    'driver.kyc_approved': {
        'en': {
            'subject': 'You are approved to drive with {brand}',
            'title': 'You are approved',
            'intro': 'Your documents have been checked and your {brand} driver account is approved.',
            'next': 'Open the app and go online to start taking trips.',
        },
        'hi': {
            'subject': 'आप {brand} के साथ ड्राइव करने के लिए स्वीकृत हैं',
            'title': 'आप स्वीकृत हैं',
            'intro': 'आपके दस्तावेज़ जाँच लिए गए हैं और आपका {brand} ड्राइवर खाता स्वीकृत है।',
            'next': 'ऐप खोलें और ट्रिप लेने के लिए ऑनलाइन जाएँ।',
        },
        'te': {
            'subject': '{brand}తో డ్రైవ్ చేయడానికి మీరు ఆమోదించబడ్డారు',
            'title': 'మీరు ఆమోదించబడ్డారు',
            'intro': 'మీ డాక్యుమెంట్లు తనిఖీ చేయబడ్డాయి, మీ {brand} డ్రైవర్ ఖాతా ఆమోదించబడింది.',
            'next': 'యాప్ తెరిచి, ట్రిప్‌లు తీసుకోవడానికి ఆన్‌లైన్‌కు వెళ్లండి.',
        },
    },

    'driver.kyc_rejected': {
        'en': {
            'subject': 'Your {brand} documents need attention',
            'title': 'Your documents need attention',
            'intro': 'We could not approve your driver account yet.',
            'reason': 'Reason: {reason}',
            'next': 'Open the app, fix the items under Documents and send them again.',
        },
        'hi': {
            'subject': 'आपके {brand} दस्तावेज़ों पर ध्यान देने की ज़रूरत है',
            'title': 'आपके दस्तावेज़ों पर ध्यान देने की ज़रूरत है',
            'intro': 'हम अभी आपका ड्राइवर खाता स्वीकृत नहीं कर सके।',
            'reason': 'कारण: {reason}',
            'next': 'ऐप खोलें, Documents में बताई गई चीज़ें ठीक करें और फिर से भेजें।',
        },
        'te': {
            'subject': 'మీ {brand} డాక్యుమెంట్లను సరిచూడాలి',
            'title': 'మీ డాక్యుమెంట్లను సరిచూడాలి',
            'intro': 'మీ డ్రైవర్ ఖాతాను ఇంకా ఆమోదించలేకపోయాము.',
            'reason': 'కారణం: {reason}',
            'next': 'యాప్ తెరిచి, Documents కింద ఉన్నవాటిని సరిచేసి మళ్లీ పంపండి.',
        },
    },

    'fleet.partner_invite': {
        'en': {
            'subject': 'You are invited to manage {fleet_name} on {brand}',
            'title': 'Your fleet partner account',
            'intro': 'You have been invited to manage the fleet {fleet_name} on {brand}.',
            'button': 'Set up your account',
            'note': 'This link can be used once.',
        },
    },

    'reports.city_ops_daily': {
        'en': {
            'subject': '{city} daily report, {date}',
            'title': '{city}, {date}',
            'completed': 'Trips completed',
            'cancelled': 'Trips cancelled',
            'fares': 'Fares',
            'refunds': 'Refunds',
            'sos': 'SOS alerts',
            'button': 'Open reports',
            'note': 'The full reports are in the console under Reports.',
        },
    },

    'approvals.waiting': {
        'en': {
            'subject': 'Approval waiting: {ref}',
            'title': 'An approval is waiting for you',
            'intro': '{ref}: {action}',
            'place': 'Where',
            'amount': 'Amount',
            'raised': 'Raised',
            'button': 'Review in the console',
            'note': 'You are getting this because you can check this request. '
                    'The person who raised it cannot approve it.',
        },
    },

    'commission.increase_notice': {
        'en': {
            'subject': 'Driver fee change from {effective_date}',
            'title': 'Driver fee change from {effective_date}',
            'intro': 'From {effective_date} the driver fee for {scope} changes from {old_rate} to {new_rate}. '
                     'It applies to trips that start on or after that date.',
            'next': 'You can review your earnings in the app, or contact driver support.',
        },
        'hi': {
            'subject': '{effective_date} से ड्राइवर शुल्क में बदलाव',
            'title': '{effective_date} से ड्राइवर शुल्क में बदलाव',
            'intro': '{effective_date} से {scope} के लिए ड्राइवर शुल्क {old_rate} से बदलकर {new_rate} हो जाएगा। '
                     'यह उस तारीख को या उसके बाद शुरू होने वाली ट्रिप पर लागू होगा।',
            'next': 'आप ऐप में अपनी कमाई देख सकते हैं, या ड्राइवर सहायता से संपर्क कर सकते हैं।',
        },
        'te': {
            'subject': '{effective_date} నుండి డ్రైవర్ ఫీజు మార్పు',
            'title': '{effective_date} నుండి డ్రైవర్ ఫీజు మార్పు',
            'intro': '{effective_date} నుండి {scope} కోసం డ్రైవర్ ఫీజు {old_rate} నుండి {new_rate}కి మారుతుంది. '
                     'ఆ తేదీన లేదా ఆ తర్వాత మొదలయ్యే ట్రిప్‌లకు ఇది వర్తిస్తుంది.',
            'next': 'మీ సంపాదనను యాప్‌లో చూడవచ్చు, లేదా డ్రైవర్ సపోర్ట్‌ను సంప్రదించవచ్చు.',
        },
    },

    'payout.missing_details': {
        'en': {
            'subject': 'Add your payout details',
            'title': 'Add your payout details',
            'intro': "We could not include you in this week's payout because no payout details are on file.",
            'next_IN': 'Add a UPI ID or bank account in the app and your earnings will be included in the next run.',
            'next_US': 'Add your bank account in the app and your earnings will be included in the next run.',
        },
        'hi': {
            'subject': 'अपनी भुगतान जानकारी जोड़ें',
            'title': 'अपनी भुगतान जानकारी जोड़ें',
            'intro': 'इस हफ़्ते के भुगतान में आपको शामिल नहीं किया जा सका क्योंकि आपकी भुगतान जानकारी दर्ज नहीं है।',
            'next_IN': 'ऐप में UPI ID या बैंक खाता जोड़ें, आपकी कमाई अगले भुगतान में शामिल हो जाएगी।',
            'next_US': 'ऐप में अपना बैंक खाता जोड़ें, आपकी कमाई अगले भुगतान में शामिल हो जाएगी।',
        },
        'te': {
            'subject': 'మీ చెల్లింపు వివరాలను జోడించండి',
            'title': 'మీ చెల్లింపు వివరాలను జోడించండి',
            'intro': 'మీ చెల్లింపు వివరాలు నమోదు కానందున ఈ వారం చెల్లింపులో మిమ్మల్ని చేర్చలేకపోయాము.',
            'next_IN': 'యాప్‌లో UPI ID లేదా బ్యాంక్ ఖాతాను జోడించండి, మీ సంపాదన తదుపరి చెల్లింపులో చేరుతుంది.',
            'next_US': 'యాప్‌లో మీ బ్యాంక్ ఖాతాను జోడించండి, మీ సంపాదన తదుపరి చెల్లింపులో చేరుతుంది.',
        },
    },

    'reports.daily_summary': {
        'en': {
            'subject': '{brand} daily report, {date}',
            'title': 'Daily report, {date}',
            'intro': 'Yesterday, {date}:',
            'note': 'The full reports are in the console under Reports.',
        },
    },

    # A receipt is a tax document whose PDF is English, so the email is English too.
    'ride.receipt': {
        'en': {
            'subject': 'Your {brand} receipt {receipt_number}',
            'greeting': 'Hi {rider_name},',
            'intro': 'Thank you for riding with {brand}. Here is your receipt.',
            'receipt_number': 'Receipt number',
            'trip': 'Trip',
            'date': 'Date',
            'pickup': 'Pickup',
            'drop': 'Drop',
            'distance': 'Distance',
            'driver': 'Driver',
            'vehicle': 'Vehicle',
            'breakdown': 'Fare breakdown',
            'total': 'Total',
            'payment_method': 'Payment method',
            'payment_status': 'Status',
            'attached': 'The full receipt is attached as a PDF.',
            'dispute': 'For any dispute about this fare, please contact support within 30 days quoting the '
                       'Receipt number above.',
        },
        # Only the subject is translated; the receipt body and PDF stay English.
        'hi': {'subject': 'आपकी {brand} रसीद {receipt_number}'},  # native review
        'te': {'subject': 'మీ {brand} రసీదు {receipt_number}'},  # native review
    },
}
