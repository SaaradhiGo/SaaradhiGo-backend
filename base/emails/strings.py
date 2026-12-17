"""Every transactional email's words, per language. The repo has no .po catalogue, so a dict per
template, as base/sms_templates.py does. Hindi and Telugu need native review (docs/email-inventory.md);
console (staff) emails are English only, like the console. A missing string falls back to English."""

LANGUAGES = ('en', 'hi', 'te')

# 16 Dec (owner): warm, plain words. Greet by first name, say what happened and what to do, one
# button, reassurance last. Hindi/Telugu are everyday conversational copy: all need native review.
STRINGS = {
    '_common': {
        'en': {
            'hello': 'Hi {first_name},',
            'hello_anon': 'Hi there,',
            'support': 'Need a hand? Contact {support}.',
            'support_app': 'Need a hand? Use Help in the {brand} app.',
            'support_reply': 'Questions? Reply to this email or use Help in the {brand} app.',
            'link_fallback': 'Button not working? Copy this link into your browser:',
            'method_upi': 'UPI ID',
            'method_bank': 'bank account',
        },
        'hi': {  # native review
            'hello': 'नमस्ते {first_name},',
            'hello_anon': 'नमस्ते,',
            'support': 'कोई सवाल हो तो {support} से संपर्क करें।',
            'support_app': 'कोई सवाल हो तो {brand} ऐप में Help पर जाएँ।',
            'support_reply': 'कोई सवाल हो तो बस इस ईमेल का जवाब दें, या {brand} ऐप में Help पर जाएँ।',
            'link_fallback': 'बटन काम नहीं कर रहा? यह लिंक अपने ब्राउज़र में खोलें:',
            'method_upi': 'UPI ID',
            'method_bank': 'बैंक खाते',
        },
        'te': {  # native review
            'hello': 'నమస్కారం {first_name},',
            'hello_anon': 'నమస్కారం,',
            'support': 'ఏమైనా సందేహాలుంటే {support} ను సంప్రదించండి.',
            'support_app': 'ఏమైనా సందేహాలుంటే {brand} యాప్‌లో Help చూడండి.',
            'support_reply': 'ఏమైనా సందేహాలుంటే ఈ ఈమెయిల్‌కు రిప్లై ఇవ్వండి, లేదా {brand} యాప్‌లో Help చూడండి.',
            'link_fallback': 'బటన్ పని చేయట్లేదా? ఈ లింక్‌ను మీ బ్రౌజర్‌లో తెరవండి:',
            'method_upi': 'UPI ID',
            'method_bank': 'బ్యాంక్ అకౌంట్',
        },
    },

    'auth.verify_email': {
        'en': {
            'subject': 'Confirm your email for {brand}',
            'title': 'Confirm your email',
            'intro': 'Tap the button below to confirm this is your email address for {brand}.',
            'button': 'Confirm my email',
            'no_link': 'Enter these codes in the app to confirm your email:',
            'note': "Once it's confirmed, you can use this email to reset your password if you ever need to.",
            'ignore': "Didn't ask for this? You can ignore this email.",
        },
        'hi': {  # native review
            'subject': '{brand} के लिए अपना ईमेल कन्फ़र्म करें',
            'title': 'अपना ईमेल कन्फ़र्म करें',
            'intro': 'यह ईमेल पता आपका ही है, यह कन्फ़र्म करने के लिए नीचे दिए बटन पर टैप करें।',
            'button': 'मेरा ईमेल कन्फ़र्म करें',
            'no_link': 'ईमेल कन्फ़र्म करने के लिए ऐप में ये कोड डालें:',
            'note': 'कन्फ़र्म होने के बाद, ज़रूरत पड़ने पर आप इसी ईमेल से अपना पासवर्ड रीसेट कर पाएँगे।',
            'ignore': 'आपने यह नहीं माँगा? तो इस ईमेल को अनदेखा कर दें।',
        },
        'te': {  # native review
            'subject': '{brand} కోసం మీ ఈమెయిల్‌ను కన్ఫర్మ్ చేయండి',
            'title': 'మీ ఈమెయిల్‌ను కన్ఫర్మ్ చేయండి',
            'intro': 'ఈ ఈమెయిల్ మీదేనని కన్ఫర్మ్ చేయడానికి కింద ఉన్న బటన్‌ను ట్యాప్ చేయండి.',
            'button': 'నా ఈమెయిల్ కన్ఫర్మ్ చేయండి',
            'no_link': 'ఈమెయిల్ కన్ఫర్మ్ చేయడానికి యాప్‌లో ఈ కోడ్‌లను ఎంటర్ చేయండి:',
            'note': 'కన్ఫర్మ్ అయిన తర్వాత, అవసరమైతే ఇదే ఈమెయిల్‌తో మీ పాస్‌వర్డ్‌ను రీసెట్ చేసుకోవచ్చు.',
            'ignore': 'మీరు దీన్ని అడగలేదా? అయితే ఈ ఈమెయిల్‌ను పట్టించుకోనవసరం లేదు.',
        },
    },

    'auth.password_reset': {
        'en': {
            'subject': 'Reset your {brand} password',
            'title': 'Reset your password',
            'intro': 'We received a request to reset your {brand} password. '
                     'Tap the button below to choose a new one.',
            'button': 'Choose a new password',
            'no_link': 'Enter these codes in the app to choose a new password:',
            'expiry': 'This link works once and expires in {hours} hours.',
            'expiry_minutes': 'This link works once and expires in {minutes} minutes.',
            'ignore': "Didn't ask for this? You can ignore this email; your password stays the same.",
        },
        'hi': {  # native review
            'subject': 'अपना {brand} पासवर्ड रीसेट करें',
            'title': 'अपना पासवर्ड रीसेट करें',
            'intro': 'हमें आपका {brand} पासवर्ड रीसेट करने की रिक्वेस्ट मिली है। '
                     'नया पासवर्ड चुनने के लिए नीचे दिए बटन पर टैप करें।',
            'button': 'नया पासवर्ड चुनें',
            'no_link': 'नया पासवर्ड चुनने के लिए ऐप में ये कोड डालें:',
            'expiry': 'यह लिंक सिर्फ़ एक बार काम करेगा और {hours} घंटे में खत्म हो जाएगा।',
            'expiry_minutes': 'यह लिंक सिर्फ़ एक बार काम करेगा और {minutes} मिनट में खत्म हो जाएगा।',
            'ignore': 'आपने यह रिक्वेस्ट नहीं की? तो इस ईमेल को अनदेखा कर दें, आपका पासवर्ड वही रहेगा।',
        },
        'te': {  # native review
            'subject': 'మీ {brand} పాస్‌వర్డ్‌ను రీసెట్ చేయండి',
            'title': 'మీ పాస్‌వర్డ్‌ను రీసెట్ చేయండి',
            'intro': 'మీ {brand} పాస్‌వర్డ్‌ను రీసెట్ చేయమని మాకు రిక్వెస్ట్ వచ్చింది. '
                     'కొత్త పాస్‌వర్డ్ ఎంచుకోవడానికి కింద ఉన్న బటన్‌ను ట్యాప్ చేయండి.',
            'button': 'కొత్త పాస్‌వర్డ్ ఎంచుకోండి',
            'no_link': 'కొత్త పాస్‌వర్డ్ ఎంచుకోవడానికి యాప్‌లో ఈ కోడ్‌లను ఎంటర్ చేయండి:',
            'expiry': 'ఈ లింక్ ఒక్కసారి మాత్రమే పని చేస్తుంది, {hours} గంటల్లో ఎక్స్‌పైర్ అవుతుంది.',
            'expiry_minutes': 'ఈ లింక్ ఒక్కసారి మాత్రమే పని చేస్తుంది, {minutes} నిమిషాల్లో ఎక్స్‌పైర్ అవుతుంది.',
            'ignore': 'మీరు ఈ రిక్వెస్ట్ చేయలేదా? ఈ ఈమెయిల్‌ను పట్టించుకోనవసరం లేదు, మీ పాస్‌వర్డ్ మారదు.',
        },
    },

    'auth.staff_invite': {
        'en': {
            'subject': 'Your {brand} account is ready',
            'title': 'Welcome to {brand}',
            'intro': "We've set up a {brand} account for you as {role}. Choose a password to get started.",
            'invited_by': 'Invited by {invited_by}.',
            'button': 'Choose your password',
            'no_link': 'Enter these codes in the app to choose your password:',
            'note': 'This link works once.',
        },
    },

    'security.password_changed': {
        'en': {
            'subject': 'Your {brand} password was changed',
            'title': 'Your password was changed',
            'intro': 'Your {brand} password was changed on {when}.',
            'sessions': "To keep your account safe, we've signed you out everywhere else.",
            'not_you': "Wasn't you? Reset your password right away and reply to this email so we can help.",
        },
        'hi': {  # native review
            'subject': 'आपका {brand} पासवर्ड बदल गया है',
            'title': 'आपका पासवर्ड बदल गया है',
            'intro': 'आपका {brand} पासवर्ड {when} को बदला गया।',
            'sessions': 'आपका खाता सुरक्षित रखने के लिए, हमने आपको बाकी सभी जगहों से साइन आउट कर दिया है।',
            'not_you': 'यह आपने नहीं किया? तुरंत अपना पासवर्ड रीसेट करें और इस ईमेल का जवाब दें, हम आपकी मदद करेंगे।',
        },
        'te': {  # native review
            'subject': 'మీ {brand} పాస్‌వర్డ్ మారింది',
            'title': 'మీ పాస్‌వర్డ్ మారింది',
            'intro': 'మీ {brand} పాస్‌వర్డ్ {when}న మార్చబడింది.',
            'sessions': 'మీ అకౌంట్ సురక్షితంగా ఉండటానికి, మిగతా అన్ని చోట్ల నుండి మిమ్మల్ని సైన్ అవుట్ చేశాము.',
            'not_you': 'ఇది మీరు చేయలేదా? వెంటనే మీ పాస్‌వర్డ్‌ను రీసెట్ చేసి, ఈ ఈమెయిల్‌కు రిప్లై ఇవ్వండి. '
                       'మేము సహాయం చేస్తాము.',
        },
    },

    'security.mfa_reset': {
        'en': {
            'subject': 'Your {brand} two-step sign-in was reset',
            'title': 'Two-step sign-in was reset',
            'intro': 'An administrator reset two-step sign-in on your {brand} console account on {when}.',
            'next': 'Next time you sign in, enter your password, then scan the new QR code with your '
                    "authenticator app. We've signed you out everywhere.",
            'not_you': "Didn't ask for this? Contact your administrator or support right away.",
        },
    },

    'driver.statement': {
        'en': {
            'subject': 'Your {brand} statement for {period}',
            'title': 'Your {period} statement',
            'intro': "Here's a quick look at what you earned in {period}.",
            'earnings': 'Trip earnings',
            'tips': 'Tips',
            'fees': '{brand} fees',
            'paid_out': 'Paid to you',
            'closing': 'Closing balance',
            'note': "You'll find every trip and payout in the app under Earnings.",
        },
        'hi': {  # native review
            'subject': '{period} का आपका {brand} स्टेटमेंट',
            'title': '{period} का आपका स्टेटमेंट',
            'intro': '{period} में आपकी कमाई की एक झलक यहाँ है।',
            'earnings': 'ट्रिप से कमाई',
            'tips': 'टिप',
            'fees': '{brand} शुल्क',
            'paid_out': 'आपको भेजा गया',
            'closing': 'अंतिम बैलेंस',
            'note': 'हर ट्रिप और भुगतान की पूरी जानकारी ऐप में Earnings में मिलेगी।',
        },
        'te': {  # native review
            'subject': '{period} కి మీ {brand} స్టేట్‌మెంట్',
            'title': '{period} కి మీ స్టేట్‌మెంట్',
            'intro': '{period}లో మీరు ఎంత సంపాదించారో ఇక్కడ చూడండి.',
            'earnings': 'ట్రిప్ సంపాదన',
            'tips': 'టిప్స్',
            'fees': '{brand} ఫీజులు',
            'paid_out': 'మీకు పంపినది',
            'closing': 'ముగింపు బ్యాలెన్స్',
            'note': 'ప్రతి ట్రిప్, ప్రతి చెల్లింపు వివరాలు యాప్‌లో Earnings కింద ఉంటాయి.',
        },
    },

    'payout.withdrawal_paid': {
        'en': {
            'subject': "We've sent your {brand} payout of {net}",
            'title': 'Your payout is on its way',
            'intro': 'We sent {net} to your {method} on {when}.',
            'amount': 'You withdrew',
            'fee': 'Payout fee',
            'net': 'Sent to you',
            'note': 'It can take up to one working day to show in your bank.',
        },
        'hi': {  # native review
            'subject': 'आपका {net} का {brand} भुगतान भेज दिया गया है',
            'title': 'आपका भुगतान भेज दिया गया है',
            'intro': 'हमने {when} को आपके {method} में {net} भेज दिए हैं।',
            'amount': 'आपने निकाले',
            'fee': 'भुगतान शुल्क',
            'net': 'आपको भेजे गए',
            'note': 'बैंक में दिखने में एक कामकाजी दिन तक लग सकता है।',
        },
        'te': {  # native review
            'subject': 'మీ {net} {brand} చెల్లింపు పంపించాము',
            'title': 'మీ చెల్లింపు పంపించాము',
            'intro': '{when}న మీ {method}కు {net} పంపించాము.',
            'amount': 'మీరు విత్‌డ్రా చేసినది',
            'fee': 'చెల్లింపు ఫీజు',
            'net': 'మీకు పంపినది',
            'note': 'మీ బ్యాంక్‌లో కనిపించడానికి ఒక పని దినం వరకు పట్టవచ్చు.',
        },
    },

    'payout.withdrawal_failed': {
        'en': {
            'subject': "Your {brand} payout of {amount} didn't go through",
            'title': "Your payout didn't go through",
            'intro': "We couldn't send your {amount} payout on {when}.",
            'next': 'Please check your payout details in the app. You can see this payout and your '
                    'wallet balance there too.',
        },
        'hi': {  # native review
            'subject': 'आपका {amount} का {brand} भुगतान नहीं हो पाया',
            'title': 'आपका भुगतान नहीं हो पाया',
            'intro': 'हम {when} को आपका {amount} का भुगतान नहीं भेज पाए।',
            'next': 'कृपया ऐप में अपनी भुगतान जानकारी देख लें। यह भुगतान और आपका वॉलेट बैलेंस भी वहीं दिखेगा।',
        },
        'te': {  # native review
            'subject': 'మీ {amount} {brand} చెల్లింపు పూర్తి కాలేదు',
            'title': 'మీ చెల్లింపు పూర్తి కాలేదు',
            'intro': '{when}న మీ {amount} చెల్లింపును పంపలేకపోయాము.',
            'next': 'దయచేసి యాప్‌లో మీ చెల్లింపు వివరాలను ఒకసారి చూడండి. '
                    'ఈ చెల్లింపు, మీ వాలెట్ బ్యాలెన్స్ కూడా అక్కడే కనిపిస్తాయి.',
        },
    },

    'driver.kyc_approved': {
        'en': {
            'subject': "You're approved to drive with {brand}",
            'title': "You're all set to drive",
            'intro': "Good news: we've checked your documents and your {brand} driver account is approved.",
            'next': "Open the app and go online whenever you're ready to start taking trips.",
        },
        'hi': {  # native review
            'subject': 'आप {brand} के साथ ड्राइव करने के लिए तैयार हैं',
            'title': 'आप ड्राइव करने के लिए तैयार हैं',
            'intro': 'अच्छी खबर! हमने आपके दस्तावेज़ देख लिए हैं और आपका {brand} ड्राइवर खाता मंज़ूर हो गया है।',
            'next': 'जब भी तैयार हों, ऐप खोलें और ट्रिप लेने के लिए ऑनलाइन हो जाएँ।',
        },
        'te': {  # native review
            'subject': '{brand}తో డ్రైవ్ చేయడానికి మీరు రెడీ',
            'title': 'మీరు డ్రైవ్ చేయడానికి రెడీ',
            'intro': 'శుభవార్త! మీ డాక్యుమెంట్లను చూశాము, మీ {brand} డ్రైవర్ అకౌంట్ ఆమోదించబడింది.',
            'next': 'మీకు వీలైనప్పుడు యాప్ తెరిచి, ట్రిప్‌లు తీసుకోవడానికి ఆన్‌లైన్‌కు వెళ్లండి.',
        },
    },

    'driver.kyc_rejected': {
        'en': {
            'subject': 'Please update your {brand} documents',
            'title': 'Please update your documents',
            'intro': "Thanks for sending your documents. We couldn't approve your driver account just yet.",
            'reason': "Here's what needs fixing: {reason}",
            'next': "Open the app, update the items under Documents and send them again. We'll take "
                    'another look.',
        },
        'hi': {  # native review
            'subject': 'कृपया अपने {brand} दस्तावेज़ अपडेट करें',
            'title': 'कृपया अपने दस्तावेज़ अपडेट करें',
            'intro': 'दस्तावेज़ भेजने के लिए धन्यवाद। हम अभी आपका ड्राइवर खाता मंज़ूर नहीं कर पाए।',
            'reason': 'क्या ठीक करना है: {reason}',
            'next': 'ऐप खोलें, Documents में बताई गई चीज़ें अपडेट करें और फिर से भेजें। हम दोबारा देखेंगे।',
        },
        'te': {  # native review
            'subject': 'దయచేసి మీ {brand} డాక్యుమెంట్లను అప్‌డేట్ చేయండి',
            'title': 'దయచేసి మీ డాక్యుమెంట్లను అప్‌డేట్ చేయండి',
            'intro': 'డాక్యుమెంట్లు పంపినందుకు ధన్యవాదాలు. మీ డ్రైవర్ అకౌంట్‌ను ఇంకా ఆమోదించలేకపోయాము.',
            'reason': 'సరిచేయాల్సింది: {reason}',
            'next': 'యాప్ తెరిచి, Documents కింద ఉన్నవాటిని అప్‌డేట్ చేసి మళ్లీ పంపండి. మేము మళ్లీ చూస్తాము.',
        },
    },

    'fleet.partner_invite': {
        'en': {
            'subject': "You're invited to manage {fleet_name} on {brand}",
            'title': 'Welcome to {brand}',
            'intro': "You've been invited to manage {fleet_name} on {brand}. Set up your account to get started.",
            'button': 'Set up your account',
            'note': 'This link works once.',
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
            'note': "You'll find the full reports in the console under Reports.",
        },
    },

    'approvals.waiting': {
        'en': {
            'subject': 'Approval waiting: {ref}',
            'title': 'A request needs your approval',
            'intro': '{ref}: {action}',
            'place': 'Where',
            'amount': 'Amount',
            'raised': 'Raised',
            'button': 'Review in the console',
            'note': "You're getting this because you can approve this request. "
                    "The person who raised it can't approve it themselves.",
        },
    },

    'commission.increase_notice': {
        'en': {
            'subject': 'Your driver fee changes on {effective_date}',
            'title': 'Your driver fee changes on {effective_date}',
            'intro': 'From {effective_date}, the driver fee for {scope} goes from {old_rate} to {new_rate}. '
                     'It applies to trips that start on or after that date.',
            'next': 'You can check your earnings in the app at any time.',
        },
        'hi': {  # native review
            'subject': '{effective_date} से आपका ड्राइवर शुल्क बदल रहा है',
            'title': '{effective_date} से आपका ड्राइवर शुल्क बदल रहा है',
            'intro': '{effective_date} से {scope} में ड्राइवर शुल्क {old_rate} से बदलकर {new_rate} हो जाएगा। '
                     'यह उस तारीख को या उसके बाद शुरू होने वाली ट्रिप पर लागू होगा।',
            'next': 'अपनी कमाई आप कभी भी ऐप में देख सकते हैं।',
        },
        'te': {  # native review
            'subject': '{effective_date} నుండి మీ డ్రైవర్ ఫీజు మారుతోంది',
            'title': '{effective_date} నుండి మీ డ్రైవర్ ఫీజు మారుతోంది',
            'intro': '{effective_date} నుండి {scope}లో డ్రైవర్ ఫీజు {old_rate} నుండి {new_rate}కి మారుతుంది. '
                     'ఆ తేదీన లేదా ఆ తర్వాత మొదలయ్యే ట్రిప్‌లకు ఇది వర్తిస్తుంది.',
            'next': 'మీ సంపాదనను ఎప్పుడైనా యాప్‌లో చూసుకోవచ్చు.',
        },
    },

    'payout.missing_details': {
        'en': {
            'subject': 'Add your payout details to get paid',
            'title': 'Add your payout details',
            'intro': "We couldn't include you in this week's payout because we don't have your payout "
                     'details yet.',
            'next_IN': "Add a UPI ID or bank account in the app, and we'll include your earnings in the "
                       'next payout.',
            'next_US': "Add your bank account in the app, and we'll include your earnings in the next payout.",
        },
        'hi': {  # native review
            'subject': 'पैसे पाने के लिए अपनी भुगतान जानकारी जोड़ें',
            'title': 'अपनी भुगतान जानकारी जोड़ें',
            'intro': 'आपकी भुगतान जानकारी हमारे पास नहीं है, इसलिए हम आपको इस हफ़्ते के भुगतान में शामिल नहीं कर पाए।',
            'next_IN': 'ऐप में UPI ID या बैंक खाता जोड़ें, हम आपकी कमाई अगले भुगतान में शामिल कर देंगे।',
            'next_US': 'ऐप में अपना बैंक खाता जोड़ें, हम आपकी कमाई अगले भुगतान में शामिल कर देंगे।',
        },
        'te': {  # native review
            'subject': 'డబ్బు పొందడానికి మీ చెల్లింపు వివరాలను జోడించండి',
            'title': 'మీ చెల్లింపు వివరాలను జోడించండి',
            'intro': 'మీ చెల్లింపు వివరాలు మా దగ్గర లేనందున, ఈ వారం చెల్లింపులో మిమ్మల్ని చేర్చలేకపోయాము.',
            'next_IN': 'యాప్‌లో UPI ID లేదా బ్యాంక్ అకౌంట్‌ను జోడించండి, మీ సంపాదనను తదుపరి చెల్లింపులో చేరుస్తాము.',
            'next_US': 'యాప్‌లో మీ బ్యాంక్ అకౌంట్‌ను జోడించండి, మీ సంపాదనను తదుపరి చెల్లింపులో చేరుస్తాము.',
        },
    },

    'reports.daily_summary': {
        'en': {
            'subject': '{brand} daily report, {date}',
            'title': 'Daily report, {date}',
            'intro': "Here's how {date} went:",
            'note': "You'll find the full reports in the console under Reports.",
        },
    },

    # A receipt is a tax document whose PDF is English, so the email is English too.
    'ride.receipt': {
        'en': {
            'subject': 'Your {brand} receipt: {day}',
            'intro': "Thanks for riding with {brand}. Here's your receipt.",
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
            'paid_card': 'Paid by card', 'paid_upi': 'Paid by UPI', 'paid_netbanking': 'Paid by netbanking',
            'paid_cash': 'Paid in cash', 'paid_online': 'Paid online',
            'attached': "We've attached the full receipt as a PDF.",
            'dispute': 'Something not right with this fare? Contact us within 30 days and quote the '
                       'receipt number above.',
        },
        # Only the subject is translated; the receipt body and PDF stay English.
        'hi': {'subject': '{day} की आपकी {brand} रसीद',  # native review
               'paid_card': 'कार्ड से भुगतान किया', 'paid_upi': 'UPI से भुगतान किया',
               'paid_netbanking': 'नेटबैंकिंग से भुगतान किया', 'paid_cash': 'नकद भुगतान किया',
               'paid_online': 'ऑनलाइन भुगतान किया'},
        'te': {'subject': '{day} నాటి మీ {brand} రసీదు',  # native review
               'paid_card': 'కార్డ్ ద్వారా చెల్లించారు', 'paid_upi': 'UPI ద్వారా చెల్లించారు',
               'paid_netbanking': 'నెట్‌బ్యాంకింగ్ ద్వారా చెల్లించారు', 'paid_cash': 'నగదు రూపంలో చెల్లించారు',
               'paid_online': 'ఆన్‌లైన్‌లో చెల్లించారు'},
    },
}
