"""Push, in-app and server-written driver texts in the account's language (round 22).

India accounts read en, te or hi; US accounts en or es; anything else English. One catalogue,
no gettext. Wire values, `type` keys and statuses are never translated. hi/te/es await native review.
"""
import re
from functools import lru_cache

from base.countries import country_of_phone

from . import seed_data

LANGUAGES = ('en', 'hi', 'te', 'es')
_BY_COUNTRY = {'US': ('en', 'es')}
_ELSEWHERE = ('en', 'hi', 'te')


def _t(en, hi, te, es):
    return {'en': en, 'hi': hi, 'te': te, 'es': es}


COPY = {
    # --- ride lifecycle (ride_copy.py). {c} is the English spelling of "canceled". -----------------
    'ride.accepted.title': _t('Ride accepted', 'राइड स्वीकार हुई', 'రైడ్ అంగీకరించబడింది', 'Viaje aceptado'),
    'ride.accepted_in_app': _t(
        'Driver {name} has accepted your ride.', 'ड्राइवर {name} ने आपकी राइड स्वीकार कर ली है।',
        'డ్రైవర్ {name} మీ రైడ్‌ను అంగీకరించారు.', 'El conductor {name} aceptó tu viaje.'),
    'ride.driver_accepted_push.title': _t('Ride accepted', 'राइड स्वीकार हुई', 'రైడ్ అంగీకరించబడింది', 'Viaje aceptado'),
    'ride.driver_accepted_push.body': _t(
        'Your driver has accepted your ride.', 'आपके ड्राइवर ने राइड स्वीकार कर ली है।',
        'మీ డ్రైవర్ రైడ్‌ను అంగీకరించారు.', 'Tu conductor aceptó el viaje.'),
    'ride.driver_arrived.title': _t('Driver arrived', 'ड्राइवर पहुँच गया', 'డ్రైవర్ చేరుకున్నారు', 'Llegó tu conductor'),
    'ride.driver_arrived.body': _t(
        'Your driver has arrived at the pickup location.', 'आपका ड्राइवर पिकअप जगह पर पहुँच गया है।',
        'మీ డ్రైవర్ పికప్ ప్రదేశానికి చేరుకున్నారు.', 'Tu conductor llegó al punto de recogida.'),
    'ride.started.title': _t('Ride started', 'राइड शुरू हुई', 'రైడ్ ప్రారంభమైంది', 'Viaje iniciado'),
    'ride.started.body': _t(
        'Your ride is now in progress.', 'आपकी राइड जारी है।', 'మీ రైడ్ కొనసాగుతోంది.', 'Tu viaje está en curso.'),
    'ride.waiting_charge_started.title': _t(
        'Waiting charge has started', 'वेटिंग चार्ज शुरू हो गया', 'వెయిటింగ్ ఛార్జ్ మొదలైంది',
        'Empezó el cargo por espera'),
    'ride.waiting_charge_started.body': _t(
        'Your driver has waited {free} min. Waiting now costs {rate}/min until your ride starts.',
        'आपका ड्राइवर {free} मिनट से इंतज़ार कर रहा है। राइड शुरू होने तक वेटिंग का {rate}/मिनट लगेगा।',
        'మీ డ్రైవర్ {free} నిమిషాలు వేచి ఉన్నారు. రైడ్ మొదలయ్యే వరకు వెయిటింగ్‌కు నిమిషానికి {rate} పడుతుంది.',
        'Tu conductor esperó {free} min. Ahora la espera cuesta {rate}/min hasta que empiece el viaje.'),
    'ride.completed.title': _t('Ride completed', 'राइड पूरी हुई', 'రైడ్ పూర్తయింది', 'Viaje completado'),
    'ride.completed.body': _t(
        'Your ride has been completed. Final fare: {fare}', 'आपकी राइड पूरी हो गई है। कुल किराया: {fare}',
        'మీ రైడ్ పూర్తయింది. మొత్తం ఛార్జీ: {fare}', 'Tu viaje terminó. Tarifa final: {fare}'),
    'ride.rider_canceled.title': _t('Ride {c}', 'राइड रद्द हुई', 'రైడ్ రద్దయింది', 'Viaje cancelado'),
    'ride.rider_canceled.body': _t(
        'Your ride has been {c}.', 'आपकी राइड रद्द कर दी गई है।', 'మీ రైడ్ రద్దు చేయబడింది.', 'Tu viaje fue cancelado.'),
    'ride.auto_canceled.title': _t('Ride {c}', 'राइड रद्द हुई', 'రైడ్ రద్దయింది', 'Viaje cancelado'),
    'ride.auto_canceled.body': _t(
        'Your ride request was automatically {c} because no driver accepted in time. Please try again.',
        'समय पर किसी ड्राइवर ने स्वीकार नहीं किया, इसलिए आपकी राइड अपने आप रद्द हो गई। कृपया फिर कोशिश करें।',
        'సమయానికి ఏ డ్రైవర్ అంగీకరించనందున మీ రైడ్ దానంతట అదే రద్దయింది. దయచేసి మళ్లీ ప్రయత్నించండి.',
        'Tu solicitud se canceló automáticamente porque ningún conductor la aceptó a tiempo. Inténtalo de nuevo.'),
    'ride.no_drivers_nearby.title': _t('Ride {c}', 'राइड रद्द हुई', 'రైడ్ రద్దయింది', 'Viaje cancelado'),
    'ride.no_drivers_nearby.body': _t(
        'Your ride request was {c}: no drivers were nearby. Please try again.',
        'आपकी राइड रद्द हुई: आसपास कोई ड्राइवर नहीं था। कृपया फिर कोशिश करें।',
        'దగ్గరలో డ్రైవర్లు లేనందున మీ రైడ్ రద్దయింది. దయచేసి మళ్లీ ప్రయత్నించండి.',
        'Tu solicitud se canceló: no había conductores cerca. Inténtalo de nuevo.'),
    'ride.operator_canceled.title': _t('Ride {c}', 'राइड रद्द हुई', 'రైడ్ రద్దయింది', 'Viaje cancelado'),
    'ride.operator_canceled.body': _t(
        '{ref} was {c} by support.', 'सपोर्ट ने {ref} रद्द कर दी।', '{ref}‌ను సపోర్ట్ రద్దు చేసింది.',
        'Soporte canceló {ref}.'),
    'ride.driver_notified_in_app.title': _t(
        'Ride {c} by rider', 'राइडर ने राइड रद्द की', 'రైడర్ రైడ్‌ను రద్దు చేశారు', 'El pasajero canceló'),
    'ride.driver_notified_in_app.body': _t(
        'Rider {c} {ref}.', 'राइडर ने {ref} रद्द कर दी।', 'రైడర్ {ref}‌ను రద్దు చేశారు.', 'El pasajero canceló {ref}.'),
    'ride.driver_notified_push.title': _t('Ride {c}', 'राइड रद्द हुई', 'రైడ్ రద్దయింది', 'Viaje cancelado'),
    'ride.driver_notified_push.body': _t(
        'Rider {c} {ref}.', 'राइडर ने {ref} रद्द कर दी।', 'రైడర్ {ref}‌ను రద్దు చేశారు.', 'El pasajero canceló {ref}.'),
    'ride.driver_canceled_rider.title': _t(
        'Driver {c} your trip', 'ड्राइवर ने आपकी ट्रिप रद्द की', 'డ్రైవర్ మీ ట్రిప్‌ను రద్దు చేశారు',
        'El conductor canceló tu viaje'),
    'ride.driver_canceled_rider.body': _t(
        'Your assigned driver {c} {ref}. Please book again if you still need a ride.',
        'आपके ड्राइवर ने {ref} रद्द कर दी। अगर अभी भी राइड चाहिए तो दोबारा बुक करें।',
        'మీ డ్రైవర్ {ref}‌ను రద్దు చేశారు. మీకు ఇంకా రైడ్ కావాలంటే మళ్లీ బుక్ చేయండి.',
        'Tu conductor canceló {ref}. Reserva de nuevo si aún necesitas un viaje.'),
    'ride.driver_canceled_frame.title': _t(
        'Driver {c}', 'ड्राइवर ने रद्द किया', 'డ్రైవర్ రద్దు చేశారు', 'Cancelado por el conductor'),
    'ride.driver_canceled_frame.body': _t(
        'Your driver {c} the trip.', 'आपके ड्राइवर ने ट्रिप रद्द कर दी।', 'మీ డ్రైవర్ ట్రిప్‌ను రద్దు చేశారు.',
        'Tu conductor canceló el viaje.'),
    'ride.new_request.title': _t(
        'New ride request', 'नई राइड रिक्वेस्ट', 'కొత్త రైడ్ అభ్యర్థన', 'Nueva solicitud de viaje'),
    'ride.new_request.body': _t(
        'You have a new ride request.', 'आपके लिए नई राइड रिक्वेस्ट है।', 'మీకు కొత్త రైడ్ అభ్యర్థన వచ్చింది.',
        'Tienes una nueva solicitud de viaje.'),
    'value.demand_near': _t(
        'Higher demand near {area}', '{area} के पास अधिक मांग', '{area} దగ్గర ఎక్కువ డిమాండ్',
        'Mayor demanda cerca de {area}'),
    'value.demand_now': _t(
        'Higher demand right now', 'अभी अधिक मांग', 'ప్రస్తుతం ఎక్కువ డిమాండ్', 'Mayor demanda en este momento'),
    'value.demand_high': _t('Higher demand', 'अधिक मांग', 'ఎక్కువ డిమాండ్', 'Mayor demanda'),
    'value.demand_low': _t('Lower demand', 'कम मांग', 'తక్కువ డిమాండ్', 'Menor demanda'),

    'value.ride_ended': _t(
        'Your ride was ended by SaaradhiGo support.', 'SaaradhiGo सपोर्ट ने आपकी राइड समाप्त कर दी।',
        'SaaradhiGo సపోర్ట్ మీ రైడ్‌ను ముగించింది.', 'El soporte de SaaradhiGo finalizó tu viaje.'),

    'value.no_driver': _t(
        'No driver accepted your request. Please try again.',
        'किसी ड्राइवर ने आपकी रिक्वेस्ट स्वीकार नहीं की। कृपया फिर कोशिश करें।',
        'ఏ డ్రైవర్ మీ అభ్యర్థనను అంగీకరించలేదు. దయచేసి మళ్లీ ప్రయత్నించండి.',
        'Ningún conductor aceptó tu solicitud. Inténtalo de nuevo.'),
    'value.no_nearby': _t(
        'No drivers nearby right now. Please try again.', 'अभी आसपास कोई ड्राइवर नहीं है। कृपया फिर कोशिश करें।',
        'ప్రస్తుతం దగ్గరలో డ్రైవర్లు లేరు. దయచేసి మళ్లీ ప్రయత్నించండి.',
        'No hay conductores cerca en este momento. Inténtalo de nuevo.'),

    # --- cancel reason appended to the driver's in-app row -----------------------------------------
    'reason.suffix': _t(' Reason: {reason}.', ' कारण: {reason}।', ' కారణం: {reason}.', ' Motivo: {reason}.'),
    'reason.no_show': _t('no show', 'ड्राइवर नहीं आया', 'రాలేదు', 'no se presentó'),
    'reason.wrong_location': _t('wrong location', 'गलत जगह', 'తప్పు ప్రదేశం', 'ubicación equivocada'),
    'reason.too_long': _t('too long', 'बहुत देर', 'చాలా ఆలస్యం', 'demasiada espera'),
    'reason.safety': _t('safety', 'सुरक्षा', 'భద్రత', 'seguridad'),
    'reason.other': _t('other', 'अन्य', 'ఇతర', 'otro'),
    'reason.changed_plans': _t('changed plans', 'योजना बदल गई', 'ప్లాన్ మారింది', 'cambio de planes'),
    'reason.booked_by_mistake': _t('booked by mistake', 'गलती से बुक हुई', 'పొరపాటున బుక్ అయింది', 'reservado por error'),

    # --- trip chat ---------------------------------------------------------------------------------
    'chat.from_driver': _t(
        'New message from your driver', 'आपके ड्राइवर का नया संदेश', 'మీ డ్రైవర్ నుండి కొత్త సందేశం',
        'Nuevo mensaje de tu conductor'),
    'chat.from_rider': _t(
        'New message from your rider', 'आपके राइडर का नया संदेश', 'మీ రైడర్ నుండి కొత్త సందేశం',
        'Nuevo mensaje de tu pasajero'),
    'chat.preview': _t(
        'Open the trip chat to read it.', 'पढ़ने के लिए ट्रिप चैट खोलें।', 'చదవడానికి ట్రిప్ చాట్ తెరవండి.',
        'Abre el chat del viaje para leerlo.'),

    # --- refunds and credits -----------------------------------------------------------------------
    'refund.title': _t('Refund Processed', 'रिफ़ंड प्रोसेस हुआ', 'రీఫండ్ ప్రాసెస్ అయింది', 'Reembolso procesado'),
    'refund.cancelled': _t(
        'Your refund of {amount} has been initiated due to cancellation.',
        'रद्द होने के कारण आपका {amount} का रिफ़ंड शुरू कर दिया गया है।',
        'రద్దు కారణంగా మీ {amount} రీఫండ్ ప్రారంభించబడింది.',
        'Se inició tu reembolso de {amount} por la cancelación.'),
    'refund.trip': _t(
        'Your refund of {amount} for {ref} has been initiated. It may take 5-7 business days to reflect in your account.',
        '{ref} का आपका {amount} का रिफ़ंड शुरू हो गया है। खाते में दिखने में 5-7 कार्य दिवस लग सकते हैं।',
        '{ref} కోసం మీ {amount} రీఫండ్ ప్రారంభమైంది. ఖాతాలో కనిపించడానికి 5-7 పని దినాలు పట్టవచ్చు.',
        'Se inició tu reembolso de {amount} por {ref}. Puede tardar de 5 a 7 días hábiles en verse en tu cuenta.'),
    'credit.refund.title': _t(
        'Refund credited as {brand} Credits', 'रिफ़ंड {brand} क्रेडिट के रूप में जमा',
        'రీఫండ్ {brand} క్రెడిట్స్‌గా జమ అయింది', 'Reembolso abonado como créditos {brand}'),
    'credit.refund.body': _t(
        '{amount} for Trip #{trip} has been added to your {brand} Credits. Use the balance towards your next ride.',
        'ट्रिप #{trip} के {amount} आपके {brand} क्रेडिट में जोड़ दिए गए हैं। इसे अगली राइड में इस्तेमाल करें।',
        'ట్రిప్ #{trip} కోసం {amount} మీ {brand} క్రెడిట్స్‌లో చేర్చబడింది. మీ తదుపరి రైడ్‌లో వాడుకోండి.',
        '{amount} del viaje #{trip} se sumó a tus créditos {brand}. Úsalo en tu próximo viaje.'),
    'credit.promo.title': _t(
        'You got {brand} Credits!', 'आपको {brand} क्रेडिट मिले!', 'మీకు {brand} క్రెడిట్స్ వచ్చాయి!',
        '¡Recibiste créditos {brand}!'),
    'credit.promo.body': _t(
        '{amount} promo credit added to your {brand} Credits. Apply at checkout on your next ride.',
        '{amount} का प्रोमो क्रेडिट आपके {brand} क्रेडिट में जोड़ा गया। अगली राइड के भुगतान पर लगाएँ।',
        '{amount} ప్రోమో క్రెడిట్ మీ {brand} క్రెడిట్స్‌లో చేరింది. తదుపరి రైడ్ చెల్లింపులో వాడండి.',
        'Se sumaron {amount} de crédito promocional a tus créditos {brand}. Úsalo al pagar tu próximo viaje.'),
    'credit.support.title': _t(
        '{brand} Credits added by Support', 'सपोर्ट ने {brand} क्रेडिट जोड़े', 'సపోర్ట్ {brand} క్రెడిట్స్ జోడించింది',
        'Soporte añadió créditos {brand}'),
    'credit.support.body': _t(
        '{amount} credit applied to your account.', 'आपके खाते में {amount} का क्रेडिट जोड़ा गया।',
        'మీ ఖాతాకు {amount} క్రెడిట్ చేర్చబడింది.', 'Se aplicó un crédito de {amount} a tu cuenta.'),

    # --- expired papers ----------------------------------------------------------------------------
    'expired.title': _t('{label} expired', '{label} की वैधता समाप्त', '{label} గడువు ముగిసింది', '{label} vencido'),
    'expired.body': _t(
        'Your {label} on file has expired. Update it in the app to resume accepting rides.',
        'आपके {label} की वैधता समाप्त हो गई है। राइड लेना जारी रखने के लिए ऐप में अपडेट करें।',
        'మీ {label} గడువు ముగిసింది. రైడ్‌లు తీసుకోవడం కొనసాగించడానికి యాప్‌లో అప్‌డేట్ చేయండి.',
        'Tu {label} registrado venció. Actualízalo en la app para volver a aceptar viajes.'),

    # --- words that arrive as template variables ---------------------------------------------------
    'value.driving_licence_l': _t('driving licence', 'ड्राइविंग लाइसेंस', 'డ్రైవింగ్ లైసెన్స్', 'licencia de conducir'),
    'value.insurance_l': _t('vehicle insurance', 'वाहन बीमा', 'వాహన బీమా', 'seguro del vehículo'),
    'value.permit_l': _t('vehicle permit', 'वाहन परमिट', 'వాహన పర్మిట్', 'permiso del vehículo'),
    'value.fitness_l': _t(
        'vehicle fitness certificate', 'वाहन फिटनेस प्रमाणपत्र', 'వాహన ఫిట్‌నెస్ సర్టిఫికెట్',
        'certificado de aptitud del vehículo'),
    'value.puc_l': _t('vehicle PUC', 'वाहन PUC', 'వాహన PUC', 'PUC del vehículo'),
    'value.credentials': _t('credentials', 'दस्तावेज़', 'పత్రాలు', 'documentos'),
    'value.driving_licence': _t('Driving licence', 'ड्राइविंग लाइसेंस', 'డ్రైవింగ్ లైసెన్స్', 'Licencia de conducir'),
    'value.insurance': _t('Vehicle insurance', 'वाहन बीमा', 'వాహన బీమా', 'Seguro del vehículo'),
    'value.permit': _t('Commercial permit', 'कमर्शियल परमिट', 'కమర్షియల్ పర్మిట్', 'Permiso comercial'),
    'value.fitness': _t('Fitness certificate', 'फिटनेस प्रमाणपत्र', 'ఫిట్‌నెస్ సర్టిఫికెట్', 'Certificado de aptitud'),
    'value.puc': _t(
        'Pollution Under Control (PUC) certificate', 'प्रदूषण नियंत्रण (PUC) प्रमाणपत्र',
        'కాలుష్య నియంత్రణ (PUC) సర్టిఫికెట్', 'Certificado de control de emisiones (PUC)'),
    'value.bank_account': _t('bank account', 'बैंक खाता', 'బ్యాంక్ ఖాతా', 'cuenta bancaria'),
    'value.upi_id': _t('UPI ID', 'UPI ID', 'UPI ID', 'UPI ID'),
    'value.hold_fraud': _t(
        'a review of recent activity', 'हाल की गतिविधि की जाँच', 'ఇటీవలి కార్యకలాపాల సమీక్ష',
        'una revisión de la actividad reciente'),
    'value.hold_dispute': _t('a dispute', 'एक विवाद', 'ఒక వివాదం', 'una disputa'),
    'value.hold_compliance': _t('a compliance check', 'अनुपालन जाँच', 'నిబంధనల తనిఖీ', 'una verificación de cumplimiento'),
    'value.hold_details': _t(
        'a check of your payout details', 'आपके भुगतान विवरण की जाँच', 'మీ చెల్లింపు వివరాల తనిఖీ',
        'una verificación de tus datos de pago'),
    'value.hold_check': _t('a check', 'एक जाँच', 'ఒక తనిఖీ', 'una verificación'),
    'value.all_classes': _t('all vehicle classes', 'सभी वाहन श्रेणियाँ', 'అన్ని వాహన తరగతులు', 'todas las categorías'),
    'value.current_rate': _t('the current rate', 'मौजूदा दर', 'ప్రస్తుత రేటు', 'la tarifa actual'),
    'value.not_charged': _t(
        'You have not been charged.', 'आपसे कोई शुल्क नहीं लिया गया।', 'మీకు ఎటువంటి ఛార్జ్ విధించలేదు.',
        'No se te ha cobrado.'),
    'value.pay_after_promo': _t(
        'You pay {amount} after your promo.', 'प्रोमो के बाद आपको {amount} देना है।',
        'ప్రోమో తర్వాత మీరు {amount} చెల్లించాలి.', 'Pagas {amount} después de tu promoción.'),
    'value.pay_driven': _t(
        'You pay {amount} for the distance driven.', 'तय की गई दूरी के लिए आपको {amount} देना है।',
        'ప్రయాణించిన దూరానికి మీరు {amount} చెల్లించాలి.', 'Pagas {amount} por la distancia recorrida.'),
    'value.earnings_pending': _t(
        'Your earnings for the distance driven are being worked out.',
        'तय की गई दूरी की आपकी कमाई का हिसाब हो रहा है।',
        'ప్రయాణించిన దూరానికి మీ సంపాదన లెక్కిస్తున్నాం.',
        'Estamos calculando tus ganancias por la distancia recorrida.'),
    'value.platform_pays_you': _t(
        'SaaradhiGo pays you {amount} for the distance driven.',
        'तय की गई दूरी के लिए SaaradhiGo आपको {amount} देगा।',
        'ప్రయాణించిన దూరానికి SaaradhiGo మీకు {amount} చెల్లిస్తుంది.',
        'SaaradhiGo te paga {amount} por la distancia recorrida.'),
    'value.you_earn': _t(
        'You earn {amount} for the distance driven, after commission.',
        'तय की गई दूरी के लिए कमीशन के बाद आपकी कमाई {amount} है।',
        'ప్రయాణించిన దూరానికి కమిషన్ తర్వాత మీ సంపాదన {amount}.',
        'Ganas {amount} por la distancia recorrida, después de la comisión.'),

    # --- the driver's platform fee, today's line and each day's explanation (fee_plans.py) ---------
    'fee.commission_each': _t(
        'Commission is taken on each trip.', 'हर ट्रिप पर कमीशन लिया जाता है।', 'ప్రతి ట్రిప్‌పై కమిషన్ తీసుకుంటారు.',
        'Se cobra una comisión en cada viaje.'),
    'fee.no_trips': _t('No trips, no fee.', 'कोई ट्रिप नहीं, कोई शुल्क नहीं।', 'ట్రిప్‌లు లేవు, రుసుము లేదు.',
                       'Sin viajes, sin cuota.'),
    'fee.waiver_launch': _t(
        'No fee: launch waiver until {date}.', 'कोई शुल्क नहीं: {date} तक लॉन्च छूट।',
        'రుసుము లేదు: {date} వరకు లాంచ్ మినహాయింపు.', 'Sin cuota: exención de lanzamiento hasta {date}.'),
    'fee.waiver_first_day': _t(
        'No fee: your first day is free (until {date}).', 'कोई शुल्क नहीं: आपका पहला दिन मुफ़्त है ({date} तक)।',
        'రుసుము లేదు: మీ మొదటి రోజు ఉచితం ({date} వరకు).', 'Sin cuota: tu primer día es gratis (hasta {date}).'),
    'fee.waiver_first_days': _t(
        'No fee: your first {n} days are free (until {date}).',
        'कोई शुल्क नहीं: आपके पहले {n} दिन मुफ़्त हैं ({date} तक)।',
        'రుసుము లేదు: మీ మొదటి {n} రోజులు ఉచితం ({date} వరకు).',
        'Sin cuota: tus primeros {n} días son gratis (hasta {date}).'),
    'fee.floor_today': _t(
        'No fee today: earnings under {amount}.', 'आज कोई शुल्क नहीं: कमाई {amount} से कम।',
        'ఈ రోజు రుసుము లేదు: సంపాదన {amount} కంటే తక్కువ.', 'Hoy sin cuota: ganancias menores de {amount}.'),
    'fee.floor_day': _t(
        'No fee on {date}: earnings under {amount}.', '{date} को कोई शुल्क नहीं: कमाई {amount} से कम।',
        '{date}న రుసుము లేదు: సంపాదన {amount} కంటే తక్కువ.', 'Sin cuota el {date}: ganancias menores de {amount}.'),
    'fee.not_in_force': _t(
        'No fee: the plan was not in force on this day.', 'कोई शुल्क नहीं: इस दिन प्लान लागू नहीं था।',
        'రుసుము లేదు: ఈ రోజు ప్లాన్ అమలులో లేదు.', 'Sin cuota: el plan no estaba vigente ese día.'),
    'fee.free_today_one': _t(
        'Today: 1 trip, no platform fee', 'आज: 1 ट्रिप, कोई प्लेटफ़ॉर्म शुल्क नहीं',
        'ఈ రోజు: 1 ట్రిప్, ప్లాట్‌ఫారమ్ రుసుము లేదు', 'Hoy: 1 viaje, sin cuota de plataforma'),
    'fee.free_today': _t(
        'Today: {n} trips, no platform fee', 'आज: {n} ट्रिप, कोई प्लेटफ़ॉर्म शुल्क नहीं',
        'ఈ రోజు: {n} ట్రిప్‌లు, ప్లాట్‌ఫారమ్ రుసుము లేదు', 'Hoy: {n} viajes, sin cuota de plataforma'),
    'fee.free_one': _t(
        '{date}: 1 trip, no platform fee', '{date}: 1 ट्रिप, कोई प्लेटफ़ॉर्म शुल्क नहीं',
        '{date}: 1 ట్రిప్, ప్లాట్‌ఫారమ్ రుసుము లేదు', '{date}: 1 viaje, sin cuota de plataforma'),
    'fee.free': _t(
        '{date}: {n} trips, no platform fee', '{date}: {n} ट्रिप, कोई प्लेटफ़ॉर्म शुल्क नहीं',
        '{date}: {n} ట్రిప్‌లు, ప్లాట్‌ఫారమ్ రుసుము లేదు', '{date}: {n} viajes, sin cuota de plataforma'),
    'fee.daily_pass_today': _t(
        'Today: daily pass {fee}', 'आज: डेली पास {fee}', 'ఈ రోజు: డైలీ పాస్ {fee}', 'Hoy: pase diario {fee}'),
    'fee.daily_pass': _t(
        '{date}: daily pass {fee}', '{date}: डेली पास {fee}', '{date}: డైలీ పాస్ {fee}', '{date}: pase diario {fee}'),
    'fee.trip_today': _t(
        'Today: 1 trip × {unit} = {fee}', 'आज: 1 ट्रिप × {unit} = {fee}', 'ఈ రోజు: 1 ట్రిప్ × {unit} = {fee}',
        'Hoy: 1 viaje × {unit} = {fee}'),
    'fee.trips_today': _t(
        'Today: {n} trips × {unit} = {fee}', 'आज: {n} ट्रिप × {unit} = {fee}', 'ఈ రోజు: {n} ట్రిప్‌లు × {unit} = {fee}',
        'Hoy: {n} viajes × {unit} = {fee}'),
    'fee.trip': _t(
        '{date}: 1 trip × {unit} = {fee}', '{date}: 1 ट्रिप × {unit} = {fee}', '{date}: 1 ట్రిప్ × {unit} = {fee}',
        '{date}: 1 viaje × {unit} = {fee}'),
    'fee.trips': _t(
        '{date}: {n} trips × {unit} = {fee}', '{date}: {n} ट्रिप × {unit} = {fee}',
        '{date}: {n} ట్రిప్‌లు × {unit} = {fee}', '{date}: {n} viajes × {unit} = {fee}'),
    'fee.cap': _t('{text} (cap {cap})', '{text} (अधिकतम {cap})', '{text} (గరిష్ఠం {cap})', '{text} (máximo {cap})'),
    'fee.refunded_day': _t(
        'Platform fee refunded for {date}', '{date} का प्लेटफ़ॉर्म शुल्क वापस किया गया',
        '{date} ప్లాట్‌ఫారమ్ రుసుము తిరిగి ఇచ్చారు', 'Cuota de plataforma reembolsada del {date}'),
    'fee.refunded': _t(
        'Platform fee refunded', 'प्लेटफ़ॉर्म शुल्क वापस किया गया', 'ప్లాట్‌ఫారమ్ రుసుము తిరిగి ఇచ్చారు',
        'Cuota de plataforma reembolsada'),

    # --- the plan in a few words -------------------------------------------------------------------
    'plan.none': _t('No platform fee', 'कोई प्लेटफ़ॉर्म शुल्क नहीं', 'ప్లాట్‌ఫారమ్ రుసుము లేదు', 'Sin cuota de plataforma'),
    'plan.percent': _t('{percent}% of each fare', 'हर किराये का {percent}%', 'ప్రతి ఛార్జీలో {percent}%',
                       '{percent}% de cada tarifa'),
    'plan.daily': _t(
        '{amount} a day, only on days you complete a trip', '{amount} प्रतिदिन, सिर्फ़ ट्रिप पूरी करने वाले दिनों पर',
        'రోజుకు {amount}, ట్రిప్ పూర్తి చేసిన రోజుల్లో మాత్రమే', '{amount} al día, solo los días que completas un viaje'),
    'plan.per_trip': _t('{amount} a trip', '{amount} प्रति ट्रिप', 'ట్రిప్‌కు {amount}', '{amount} por viaje'),
    'plan.floor': _t(
        ' on days you earn {amount} or more', ' (जिन दिनों कमाई {amount} या अधिक हो)',
        ' (మీ సంపాదన {amount} లేదా ఎక్కువ ఉన్న రోజుల్లో)', ' los días que ganas {amount} o más'),
    'plan.free_after': _t(', free after {n} trips', ', {n} ट्रिप के बाद मुफ़्त', ', {n} ట్రిప్‌ల తర్వాత ఉచితం',
                          ', gratis después de {n} viajes'),
    'plan.cap': _t(', at most {amount} a day', ', दिन में अधिकतम {amount}', ', రోజుకు గరిష్ఠంగా {amount}',
                   ', máximo {amount} al día'),
    'plan.commission': _t(
        'A commission on each trip, shown on every trip', 'हर ट्रिप पर कमीशन, जो हर ट्रिप पर दिखाया जाता है',
        'ప్రతి ట్రిప్‌పై కమిషన్, ప్రతి ట్రిప్‌లో చూపబడుతుంది', 'Una comisión por viaje, indicada en cada viaje'),
    'plan.waiver': _t(
        'no fee until {date}, then {words}', '{date} तक कोई शुल्क नहीं, उसके बाद {words}',
        '{date} వరకు రుసుము లేదు, తర్వాత {words}', 'sin cuota hasta {date}, después {words}'),
    'plan.notice': _t('From {date}: {words}', '{date} से: {words}', '{date} నుండి: {words}', 'Desde {date}: {words}'),
    'plan.name.daily': _t('Daily plan', 'डेली प्लान', 'డైలీ ప్లాన్', 'Plan diario'),
    'plan.name.per_trip': _t('Per-trip plan', 'प्रति-ट्रिप प्लान', 'ట్రిప్‌వారీ ప్లాన్', 'Plan por viaje'),
    'plan.name.fair_share': _t('Fair-share plan', 'फ़ेयर-शेयर प्लान', 'ఫెయిర్-షేర్ ప్లాన్', 'Plan de reparto justo'),
    'plan.name.commission': _t('Commission plan', 'कमीशन प्लान', 'కమిషన్ ప్లాన్', 'Plan de comisión'),
    'plan.name.platform': _t('Platform fee', 'प्लेटफ़ॉर्म शुल्क', 'ప్లాట్‌ఫారమ్ రుసుము', 'Cuota de plataforma'),

    # --- tolls and fees: the offer card (driver) and the receipt notes -----------------------------
    # Round 22 re-run: the fee's name as the console names it ("Airport fee (BOI)").
    'extra.label_airport': _t('Airport fee ({where})', 'एयरपोर्ट शुल्क ({where})', 'ఎయిర్‌పోర్ట్ రుసుము ({where})',
                              'Tarifa de aeropuerto ({where})'),
    'extra.label_airport_plain': _t('Airport fee', 'एयरपोर्ट शुल्क', 'ఎయిర్‌పోర్ట్ రుసుము', 'Tarifa de aeropuerto'),
    'extra.remit': _t(
        'Collected from the rider and paid by SaaradhiGo to {who}. You pay nothing.',
        'राइडर से लिया जाता है और SaaradhiGo {who} को भुगतान करता है। आपको कुछ नहीं देना।',
        'రైడర్ నుండి వసూలు చేసి SaaradhiGo {who}కు చెల్లిస్తుంది. మీరు ఏమీ చెల్లించనక్కర్లేదు.',
        'Se cobra al pasajero y SaaradhiGo lo paga ({who}). Tú no pagas nada.'),
    'extra.remit_cash': _t(
        'Collected from the rider in the cash fare. SaaradhiGo pays {who} and takes it from your balance.',
        'नकद किराये में राइडर से लिया जाता है। SaaradhiGo {who} को भुगतान करता है और यह आपके बैलेंस से काटता है।',
        'నగదు ఛార్జీలో రైడర్ నుండి వసూలవుతుంది. SaaradhiGo {who}కు చెల్లించి మీ బ్యాలెన్స్ నుండి తీసుకుంటుంది.',
        'Va incluido en la tarifa en efectivo. SaaradhiGo lo paga ({who}) y lo descuenta de tu saldo.'),
    'extra.pay_plaza': _t(
        'You pay it at the plaza. Paid back to you in full with this trip.',
        'आप इसे टोल प्लाज़ा पर देंगे। इस ट्रिप के साथ पूरी रकम आपको वापस मिलेगी।',
        'దీన్ని మీరు టోల్ ప్లాజా వద్ద చెల్లిస్తారు. ఈ ట్రిప్‌తో పూర్తిగా మీకు తిరిగి వస్తుంది.',
        'Lo pagas en la caseta. Se te devuelve completo con este viaje.'),
    'extra.pay_gate': _t(
        'You pay it at the gate. Paid back to you in full with this trip.',
        'आप इसे गेट पर देंगे। इस ट्रिप के साथ पूरी रकम आपको वापस मिलेगी।',
        'దీన్ని మీరు గేట్ వద్ద చెల్లిస్తారు. ఈ ట్రిప్‌తో పూర్తిగా మీకు తిరిగి వస్తుంది.',
        'Lo pagas en la entrada. Se te devuelve completo con este viaje.'),
    'extra.pay_plaza_cash': _t(
        'You pay it at the plaza. It is in the cash fare you collect.',
        'आप इसे टोल प्लाज़ा पर देंगे। यह आपके लिए जाने वाले नकद किराये में शामिल है।',
        'దీన్ని మీరు టోల్ ప్లాజా వద్ద చెల్లిస్తారు. ఇది మీరు తీసుకునే నగదు ఛార్జీలో ఉంది.',
        'Lo pagas en la caseta. Va incluido en la tarifa en efectivo que cobras.'),
    'extra.pay_gate_cash': _t(
        'You pay it at the gate. It is in the cash fare you collect.',
        'आप इसे गेट पर देंगे। यह आपके लिए जाने वाले नकद किराये में शामिल है।',
        'దీన్ని మీరు గేట్ వద్ద చెల్లిస్తారు. ఇది మీరు తీసుకునే నగదు ఛార్జీలో ఉంది.',
        'Lo pagas en la entrada. Va incluido en la tarifa en efectivo que cobras.'),
    'value.airport': _t('the airport', 'एयरपोर्ट', 'ఎయిర్‌పోర్ట్', 'aeropuerto'),
    'value.venue': _t('the venue', 'आयोजन स्थल', 'వేదిక', 'recinto'),
    'value.toll_operator': _t('the toll operator', 'टोल संचालक', 'టోల్ నిర్వాహకుడు', 'operador del peaje'),
    'value.authority': _t('the authority', 'प्राधिकरण', 'అధికార సంస్థ', 'autoridad'),
    'note.remit': _t(
        'Collected on behalf of {who}. SaaradhiGo pays it.', '{who} की ओर से लिया गया। SaaradhiGo इसका भुगतान करता है।',
        '{who} తరఫున వసూలు చేశారు. SaaradhiGo చెల్లిస్తుంది.', 'Cobrado en nombre de {who}. SaaradhiGo lo paga.'),
    'note.toll': _t(
        'Collected on behalf of the toll operator. Your driver pays it at the plaza.',
        'टोल संचालक की ओर से लिया गया। आपका ड्राइवर इसे प्लाज़ा पर देता है।',
        'టోల్ నిర్వాహకుడి తరఫున వసూలు చేశారు. మీ డ్రైవర్ ప్లాజా వద్ద చెల్లిస్తారు.',
        'Cobrado en nombre del operador del peaje. Tu conductor lo paga en la caseta.'),
    'note.venue': _t(
        'Collected on behalf of the venue. Your driver pays it at the gate.',
        'आयोजन स्थल की ओर से लिया गया। आपका ड्राइवर इसे गेट पर देता है।',
        'వేదిక తరఫున వసూలు చేశారు. మీ డ్రైవర్ గేట్ వద్ద చెల్లిస్తారు.',
        'Cobrado en nombre del recinto. Tu conductor lo paga en la entrada.'),
    'note.airport': _t(
        'Collected on behalf of the airport. Your driver pays it at the gate.',
        'एयरपोर्ट की ओर से लिया गया। आपका ड्राइवर इसे गेट पर देता है।',
        'ఎయిర్‌పోర్ట్ తరఫున వసూలు చేశారు. మీ డ్రైవర్ గేట్ వద్ద చెల్లిస్తారు.',
        'Cobrado en nombre del aeropuerto. Tu conductor lo paga en la entrada.'),
    'note.on_behalf_title': _t(
        'Collected on behalf of others', 'दूसरों की ओर से लिया गया', 'ఇతరుల తరఫున వసూలు చేసినవి',
        'Cobrado en nombre de terceros'),

    # --- receipt labels the rider app shows (round 22: a Spanish rider saw them in English) -----------
    'invoice.receipt': _t('Receipt', 'रसीद', 'రసీదు', 'Recibo'),
    'invoice.tax_invoice': _t('Tax invoice', 'कर चालान', 'పన్ను ఇన్వాయిస్', 'Factura fiscal'),
    'invoice.fare': _t('Fare', 'किराया', 'ఛార్జీ', 'Tarifa'),
    'invoice.booking_fee': _t('Booking fee', 'बुकिंग शुल्क', 'బుకింగ్ ఫీజు', 'Tarifa de reserva'),
    'invoice.base_fare': _t('Base fare', 'मूल किराया', 'మూల ఛార్జీ', 'Tarifa base'),
    'invoice.distance_time': _t('Distance and time', 'दूरी और समय', 'దూరం మరియు సమయం', 'Distancia y tiempo'),
    'invoice.waiting_free': _t('Waiting ({minutes} min after {free} free)', 'प्रतीक्षा ({free} मुफ़्त के बाद {minutes} मिनट)',
                               'వేచి ఉండటం ({free} ఉచితం తర్వాత {minutes} నిమి)', 'Espera ({minutes} min después de {free} gratis)'),
    'invoice.waiting': _t('Waiting ({minutes} min)', 'प्रतीक्षा ({minutes} मिनट)', 'వేచి ఉండటం ({minutes} నిమి)',
                          'Espera ({minutes} min)'),
    'invoice.charged_at_end': _t('Charged at trip end', 'यात्रा के अंत में लिया गया', 'ప్రయాణం చివర వసూలు చేశాం',
                                 'Cobrado al final del viaje'),
    'invoice.second_waiting': _t('Second charge: waiting', 'दूसरा शुल्क: प्रतीक्षा', 'రెండో ఛార్జ్: వేచి ఉండటం',
                                 'Segundo cargo: espera'),
    'invoice.second_fee': _t('Second charge: cancellation fee', 'दूसरा शुल्क: रद्द करने का शुल्क',
                             'రెండో ఛార్జ్: రద్దు ఫీజు', 'Segundo cargo: cargo por cancelación'),
    'invoice.second_both': _t('Second charge: waiting and cancellation fee', 'दूसरा शुल्क: प्रतीक्षा और रद्द करने का शुल्क',
                              'రెండో ఛార్జ్: వేచి ఉండటం మరియు రద్దు ఫీజు', 'Segundo cargo: espera y cargo por cancelación'),
    'invoice.cancel_fee': _t('Cancellation fee (trip {trip})', 'रद्द करने का शुल्क (यात्रा {trip})',
                             'రద్దు ఫీజు (ప్రయాణం {trip})', 'Cargo por cancelación (viaje {trip})'),

    # --- payout setup line and buttons, toll claim status ------------------------------------------
    'payout.add': _t(
        'Add a bank account or UPI ID to get paid.', 'भुगतान पाने के लिए बैंक खाता या UPI ID जोड़ें।',
        'చెల్లింపు పొందడానికి బ్యాంక్ ఖాతా లేదా UPI ID చేర్చండి.', 'Añade una cuenta bancaria o UPI ID para cobrar.'),
    'payout.add_us': _t(
        'Add a bank account to get paid.', 'भुगतान पाने के लिए बैंक खाता जोड़ें।',
        'చెల్లింపు పొందడానికి బ్యాంక్ ఖాతా చేర్చండి.', 'Añade una cuenta bancaria para cobrar.'),
    'payout.finish': _t(
        'Finish your Stripe setup to get paid.', 'भुगतान पाने के लिए अपना Stripe सेटअप पूरा करें।',
        'చెల్లింపు పొందడానికి మీ Stripe సెటప్ పూర్తి చేయండి.', 'Termina tu configuración de Stripe para cobrar.'),
    'payout.fix': _t(
        '{method}: we could not verify it. Check the details.', '{method}: हम इसकी पुष्टि नहीं कर सके। विवरण जाँचें।',
        '{method}: దీన్ని ధృవీకరించలేకపోయాం. వివరాలు తనిఖీ చేయండి.',
        '{method}: no pudimos verificarlo. Revisa los datos.'),
    'payout.verifying': _t(
        '{method} added. We are checking it; payouts start once it is confirmed.',
        '{method} जोड़ा गया। हम जाँच कर रहे हैं; पुष्टि होते ही भुगतान शुरू होंगे।',
        '{method} చేర్చబడింది. తనిఖీ చేస్తున్నాం; ధృవీకరణ తర్వాత చెల్లింపులు మొదలవుతాయి.',
        '{method} añadido. Lo estamos revisando; los pagos empiezan cuando se confirme.'),
    'payout.activation': _t(
        '{method} added. Nothing more to do: payouts start once SaaradhiGo activates your payout account.',
        '{method} जोड़ा गया। आपको और कुछ नहीं करना: SaaradhiGo आपका भुगतान खाता चालू करते ही भुगतान शुरू होंगे।',
        '{method} చేర్చబడింది. మీరు ఇంకేమీ చేయనక్కర్లేదు: SaaradhiGo మీ చెల్లింపు ఖాతాను యాక్టివేట్ చేయగానే మొదలవుతాయి.',
        '{method} añadido. No tienes que hacer nada más: los pagos empiezan cuando SaaradhiGo active tu cuenta.'),
    'payout.held': _t(
        '{method} was just changed, so payouts pause for 24 hours.',
        '{method} अभी बदला गया है, इसलिए भुगतान 24 घंटे रुके रहेंगे।',
        '{method} ఇప్పుడే మార్చబడింది, కాబట్టి చెల్లింపులు 24 గంటలు ఆగుతాయి.',
        '{method} se acaba de cambiar, así que los pagos se pausan 24 horas.'),
    'payout.ready': _t(
        '{method} added. Your payouts go here.', '{method} जोड़ा गया। आपके भुगतान यहीं आएँगे।',
        '{method} చేర్చబడింది. మీ చెల్లింపులు ఇక్కడికే వస్తాయి.', '{method} añadido. Tus pagos llegan aquí.'),
    'payout.bank_masked': _t('Bank account ••{last}', 'बैंक खाता ••{last}', 'బ్యాంక్ ఖాతా ••{last}', 'Cuenta bancaria ••{last}'),
    'payout.action_add': _t('Set up payouts', 'भुगतान सेट करें', 'చెల్లింపులు సెటప్ చేయండి', 'Configurar pagos'),
    'payout.action_finish': _t(
        'Finish payout setup', 'भुगतान सेटअप पूरा करें', 'చెల్లింపు సెటప్ పూర్తి చేయండి', 'Terminar la configuración'),
    'payout.action_fix': _t(
        'Fix payout details', 'भुगतान विवरण ठीक करें', 'చెల్లింపు వివరాలు సరిచేయండి', 'Corregir datos de pago'),
    'claim.submitted': _t('Waiting for review', 'समीक्षा बाकी', 'సమీక్ష కోసం వేచి ఉంది', 'Pendiente de revisión'),
    'claim.second': _t(
        'Waiting for a second approval', 'दूसरी मंज़ूरी बाकी', 'రెండో ఆమోదం కోసం వేచి ఉంది',
        'Pendiente de una segunda aprobación'),
    'claim.paid': _t('Paid back', 'वापस भुगतान हुआ', 'తిరిగి చెల్లించారు', 'Devuelto'),
    'claim.rejected': _t('Not paid', 'भुगतान नहीं हुआ', 'చెల్లించలేదు', 'No pagado'),
}

# Dispatcher templates (push and in-app). English is the shipped template copy (seed_data).
_TEMPLATE_WORDS = {
    (seed_data.COMMISSION, 'in_app'): dict(
        title=('{effective_date} से ड्राइवर शुल्क में बदलाव', '{effective_date} నుండి డ్రైవర్ రుసుము మార్పు',
               'Cambio de la cuota de conductor desde {effective_date}'),
        body=('{effective_date} से {scope} का ड्राइवर शुल्क {old_rate} से {new_rate} हो जाएगा। '
              'यह उस तारीख को या बाद में शुरू होने वाली ट्रिप पर लागू होगा।',
              '{effective_date} నుండి {scope} డ్రైవర్ రుసుము {old_rate} నుండి {new_rate}కు మారుతుంది. '
              'ఆ తేదీన లేదా తర్వాత మొదలయ్యే ట్రిప్‌లకు వర్తిస్తుంది.',
              'Desde {effective_date}, la cuota de conductor de {scope} pasa de {old_rate} a {new_rate}. '
              'Se aplica a los viajes que empiecen ese día o después.')),
    (seed_data.COMMISSION, 'push'): dict(
        title=('{effective_date} से ड्राइवर शुल्क में बदलाव', '{effective_date} నుండి డ్రైవర్ రుసుము మార్పు',
               'Cambio de la cuota de conductor desde {effective_date}'),
        body=('आपका ड्राइवर शुल्क {old_rate} से {new_rate} हो रहा है। विवरण ऐप में है।',
              'మీ డ్రైవర్ రుసుము {old_rate} నుండి {new_rate}కు మారుతోంది. వివరాలు యాప్‌లో ఉన్నాయి.',
              'Tu cuota de conductor pasa de {old_rate} a {new_rate}. Los detalles están en la app.')),
    (seed_data.PAYOUT, 'in_app'): dict(
        title=('भुगतान विवरण जोड़ें', 'చెల్లింపు వివరాలు చేర్చండి', 'Añade tus datos de pago'),
        body=('आपके भुगतान विवरण नहीं होने के कारण इस हफ़्ते के भुगतान में आपको शामिल नहीं कर सके। '
              'कमाई पाने के लिए ऐप में UPI ID या बैंक खाता जोड़ें।',
              'మీ చెల్లింపు వివరాలు లేనందున ఈ వారం చెల్లింపులో మిమ్మల్ని చేర్చలేకపోయాం. '
              'సంపాదన పొందడానికి యాప్‌లో UPI ID లేదా బ్యాంక్ ఖాతా చేర్చండి.',
              'No pudimos incluirte en el pago de esta semana porque no hay datos de pago. '
              'Añade una cuenta bancaria en la app para recibir tus ganancias.')),
    (seed_data.PAYOUT, 'push'): dict(
        title=('भुगतान विवरण जोड़ें', 'చెల్లింపు వివరాలు చేర్చండి', 'Añade tus datos de pago'),
        body=('इस हफ़्ते के भुगतान में आप शामिल नहीं हुए। ऐप में UPI ID या बैंक खाता जोड़ें।',
              'ఈ వారం చెల్లింపులో మీరు చేరలేదు. యాప్‌లో UPI ID లేదా బ్యాంక్ ఖాతా చేర్చండి.',
              'Quedaste fuera del pago de esta semana. Añade una cuenta bancaria en la app.')),
    (seed_data.OPERATOR_CANCELLED, 'in_app'): dict(
        title=('आपकी राइड रद्द हुई', 'మీ రైడ్ రద్దయింది', 'Tu viaje fue cancelado'),
        body=('ट्रिप {trip_id} SaaradhiGo सपोर्ट ने रद्द की क्योंकि वह आगे नहीं बढ़ सकती थी। '
              'आपसे कोई शुल्क नहीं लिया गया। आप कभी भी दोबारा बुक कर सकते हैं।',
              'ట్రిప్ {trip_id} కొనసాగలేకపోయినందున SaaradhiGo సపోర్ట్ రద్దు చేసింది. '
              'మీకు ఛార్జ్ విధించలేదు. ఎప్పుడైనా మళ్లీ బుక్ చేయవచ్చు.',
              'El soporte de SaaradhiGo canceló el viaje {trip_id} porque no podía realizarse. '
              'No se te ha cobrado. Puedes reservar de nuevo cuando quieras.')),
    (seed_data.OPERATOR_CANCELLED, 'push'): dict(
        title=('आपकी राइड रद्द हुई', 'మీ రైడ్ రద్దయింది', 'Tu viaje fue cancelado'),
        body=('सपोर्ट ने ट्रिप {trip_id} रद्द की। आपसे कोई शुल्क नहीं लिया गया।',
              'సపోర్ట్ ట్రిప్ {trip_id}‌ను రద్దు చేసింది. మీకు ఛార్జ్ విధించలేదు.',
              'Soporte canceló el viaje {trip_id}. No se te ha cobrado.')),
    (seed_data.OPERATOR_ENDED_RIDER, 'in_app'): dict(
        title=('आपकी राइड समाप्त की गई', 'మీ రైడ్ ముగించబడింది', 'Tu viaje fue finalizado'),
        body=('SaaradhiGo सपोर्ट ने ट्रिप {trip_id} समाप्त की। {charge_text}',
              'SaaradhiGo సపోర్ట్ ట్రిప్ {trip_id}‌ను ముగించింది. {charge_text}',
              'El soporte de SaaradhiGo finalizó el viaje {trip_id}. {charge_text}')),
    (seed_data.OPERATOR_ENDED_RIDER, 'push'): dict(
        title=('आपकी राइड समाप्त की गई', 'మీ రైడ్ ముగించబడింది', 'Tu viaje fue finalizado'),
        body=('SaaradhiGo ने ट्रिप {trip_id} समाप्त की। {charge_text}',
              'SaaradhiGo ట్రిప్ {trip_id}‌ను ముగించింది. {charge_text}',
              'SaaradhiGo finalizó el viaje {trip_id}. {charge_text}')),
    (seed_data.OPERATOR_ENDED_DRIVER, 'in_app'): dict(
        title=('आपकी ट्रिप समाप्त की गई', 'మీ ట్రిప్ ముగించబడింది', 'Tu viaje fue finalizado'),
        body=('SaaradhiGo सपोर्ट ने ट्रिप {trip_id} समाप्त की। {earnings_text} आप नई ट्रिप ले सकते हैं।',
              'SaaradhiGo సపోర్ట్ ట్రిప్ {trip_id}‌ను ముగించింది. {earnings_text} మీరు కొత్త ట్రిప్‌లు తీసుకోవచ్చు.',
              'El soporte de SaaradhiGo finalizó el viaje {trip_id}. {earnings_text} Ya puedes aceptar viajes.')),
    (seed_data.OPERATOR_ENDED_DRIVER, 'push'): dict(
        title=('आपकी ट्रिप समाप्त की गई', 'మీ ట్రిప్ ముగించబడింది', 'Tu viaje fue finalizado'),
        body=('SaaradhiGo ने ट्रिप {trip_id} समाप्त की। {earnings_text}',
              'SaaradhiGo ట్రిప్ {trip_id}‌ను ముగించింది. {earnings_text}',
              'SaaradhiGo finalizó el viaje {trip_id}. {earnings_text}')),
    (seed_data.INCENTIVE_PROGRESS, 'in_app'): dict(
        title=('{name}: {target} में से {done} ट्रिप', '{name}: {target}లో {done} ట్రిప్‌లు',
               '{name}: {done} de {target} viajes'),
        body=('आपने {name} के लिए {target} में से {done} ट्रिप पूरी की हैं। जारी रखें।',
              '{name} కోసం మీరు {target}లో {done} ట్రిప్‌లు పూర్తి చేశారు. కొనసాగించండి.',
              'Completaste {done} de {target} viajes de {name}. Sigue así.')),
    (seed_data.INCENTIVE_PROGRESS, 'push'): dict(
        title=('{name}: {target} में से {done} ट्रिप', '{name}: {target}లో {done} ట్రిప్‌లు',
               '{name}: {done} de {target} viajes'),
        body=('{target} में से {done} ट्रिप पूरी। जारी रखें।', '{target}లో {done} ట్రిప్‌లు పూర్తి. కొనసాగించండి.',
              '{done} de {target} viajes hechos. Sigue así.')),
    (seed_data.INCENTIVE_COMPLETED, 'in_app'): dict(
        title=('आपने {name} पूरा किया', 'మీరు {name} పూర్తి చేశారు', 'Completaste {name}'),
        body=('{name} के लिए आपने {reward} कमाए। यह आपके बैलेंस में जुड़ गया है और अगले साप्ताहिक भुगतान में '
              'बिना ड्राइवर शुल्क के मिलेगा।',
              '{name} కోసం మీరు {reward} సంపాదించారు. ఇది మీ బ్యాలెన్స్‌లో చేరింది, తదుపరి వారపు చెల్లింపులో '
              'డ్రైవర్ రుసుము లేకుండా వస్తుంది.',
              'Ganaste {reward} por {name}. Se sumó a tu saldo y se paga en tu próximo pago semanal, '
              'sin cuota de conductor.')),
    (seed_data.INCENTIVE_COMPLETED, 'push'): dict(
        title=('आपने {name} पूरा किया', 'మీరు {name} పూర్తి చేశారు', 'Completaste {name}'),
        body=('आपने {reward} कमाए। यह अगले साप्ताहिक भुगतान में आएगा।',
              'మీరు {reward} సంపాదించారు. ఇది తదుపరి వారపు చెల్లింపులో వస్తుంది.',
              'Ganaste {reward}. Llegará en tu próximo pago semanal.')),
    (seed_data.REFERRAL_REWARD, 'in_app'): dict(
        title=('रेफ़रल इनाम मिला', 'రిఫరల్ బహుమతి వచ్చింది', 'Recompensa por referido'),
        body=('आपने रेफ़रल के लिए {reward} कमाए।', 'రిఫరల్‌కు మీరు {reward} సంపాదించారు.',
              'Ganaste {reward} por un referido.')),
    (seed_data.REFERRAL_REWARD, 'push'): dict(
        title=('रेफ़रल इनाम मिला', 'రిఫరల్ బహుమతి వచ్చింది', 'Recompensa por referido'),
        body=('आपने रेफ़रल के लिए {reward} कमाए।', 'రిఫరల్‌కు మీరు {reward} సంపాదించారు.',
              'Ganaste {reward} por un referido.')),
    (seed_data.PAYOUT_REVERSED, 'in_app'): dict(
        title=('आपका भुगतान वापस आ गया', 'మీ చెల్లింపు తిరిగి వచ్చింది', 'Tu pago fue devuelto'),
        body=('आपके बैंक ने {amount} का भुगतान लौटा दिया। वह आपके बैलेंस में वापस है। '
              'कृपया ऐप में भुगतान विवरण जाँचें।',
              'మీ బ్యాంక్ {amount} చెల్లింపును తిరిగి పంపింది. అది మీ బ్యాలెన్స్‌లో ఉంది. '
              'యాప్‌లో చెల్లింపు వివరాలు తనిఖీ చేయండి.',
              'Tu banco devolvió tu pago de {amount}. Está de nuevo en tu saldo. '
              'Revisa tus datos de pago en la app.')),
    (seed_data.PAYOUT_REVERSED, 'push'): dict(
        title=('आपका भुगतान वापस आ गया', 'మీ చెల్లింపు తిరిగి వచ్చింది', 'Tu pago fue devuelto'),
        body=('आपके बैंक ने {amount} लौटा दिए। वह आपके बैलेंस में वापस है।',
              'మీ బ్యాంక్ {amount} తిరిగి పంపింది. అది మీ బ్యాలెన్స్‌లో ఉంది.',
              'Tu banco devolvió {amount}. Está de nuevo en tu saldo.')),
    (seed_data.PICKUP_CODE_REMINDER, 'in_app'): dict(
        title=('आपका पिकअप कोड', 'మీ పికప్ కోడ్', 'Tu código de recogida'),
        body=('ट्रिप {trip_id} का पिकअप कोड ऐप की राइड स्क्रीन पर है। इसे गाड़ी में बैठने पर ही ड्राइवर को बताएँ।',
              'ట్రిప్ {trip_id} పికప్ కోడ్ యాప్ రైడ్ స్క్రీన్‌పై ఉంది. కారు ఎక్కినప్పుడే డ్రైవర్‌కు చెప్పండి.',
              'El código de recogida del viaje {trip_id} está en la pantalla del viaje. '
              'Dáselo al conductor solo al subir.')),
    (seed_data.PICKUP_CODE_REMINDER, 'push'): dict(
        title=('आपका पिकअप कोड', 'మీ పికప్ కోడ్', 'Tu código de recogida'),
        body=('ट्रिप {trip_id} का पिकअप कोड देखने के लिए SaaradhiGo खोलें।',
              'ట్రిప్ {trip_id} పికప్ కోడ్ చూడటానికి SaaradhiGo తెరవండి.',
              'Abre SaaradhiGo para ver el código de recogida del viaje {trip_id}.')),
    (seed_data.PROMO_AVAILABLE, 'in_app'): dict(
        title=('आपके लिए नया ऑफ़र', 'మీ కోసం కొత్త ఆఫర్', 'Una nueva oferta para ti'),
        body=('{offer}', '{offer}', '{offer}')),
    (seed_data.PROMO_AVAILABLE, 'push'): dict(
        title=('आपके लिए नया ऑफ़र', 'మీ కోసం కొత్త ఆఫర్', 'Una nueva oferta para ti'),
        body=('{offer}', '{offer}', '{offer}')),
    (seed_data.PAYOUT_DETAILS_CHANGED, 'in_app'): dict(
        title=('आपके भुगतान विवरण बदल गए', 'మీ చెల్లింపు వివరాలు మారాయి', 'Tus datos de pago cambiaron'),
        body=('आपके भुगतान का {method} बदला गया। सुरक्षा के लिए भुगतान 24 घंटे रुकेंगे। '
              'अगर यह आपने नहीं किया, तो अभी ड्राइवर सपोर्ट से संपर्क करें।',
              'మీ చెల్లింపుల {method} మార్చబడింది. భద్రత కోసం చెల్లింపులు 24 గంటలు ఆగుతాయి. '
              'ఈ మార్పు మీరు చేయకపోతే వెంటనే డ్రైవర్ సపోర్ట్‌ను సంప్రదించండి.',
              'Se cambió tu {method} para pagos. Por seguridad, los pagos esperan 24 horas. '
              'Si no fuiste tú, contacta ya con el soporte para conductores.')),
    (seed_data.PAYOUT_DETAILS_CHANGED, 'push'): dict(
        title=('आपके भुगतान विवरण बदल गए', 'మీ చెల్లింపు వివరాలు మారాయి', 'Tus datos de pago cambiaron'),
        body=('आपका {method} बदला गया। भुगतान 24 घंटे रुकेंगे। आपने नहीं? सपोर्ट से संपर्क करें।',
              'మీ {method} మార్చబడింది. చెల్లింపులు 24 గంటలు ఆగుతాయి. మీరు కాదా? సపోర్ట్‌ను సంప్రదించండి.',
              'Se cambió tu {method}. Los pagos esperan 24 horas. ¿No fuiste tú? Contacta con soporte.')),
    (seed_data.PAYOUT_HELD, 'in_app'): dict(
        title=('आपके भुगतान रुके हुए हैं', 'మీ చెల్లింపులు నిలిపివేయబడ్డాయి', 'Tus pagos están retenidos'),
        body=('{reason} पूरी होने तक, {until} तक आपके भुगतान रुके हैं। आपकी कमाई सुरक्षित है और पूरा होने पर '
              'मिलेगी। सवाल हों तो ऐप में ड्राइवर सपोर्ट से संपर्क करें।',
              '{reason} పూర్తయ్యే వరకు, {until} వరకు మీ చెల్లింపులు నిలిపాం. మీ సంపాదన సురక్షితం, అది పూర్తయ్యాక '
              'చెల్లిస్తాం. ప్రశ్నలుంటే యాప్‌లో డ్రైవర్ సపోర్ట్‌ను సంప్రదించండి.',
              'Tus pagos están retenidos hasta el {until} mientras completamos {reason}. Tus ganancias están '
              'seguras y se pagan al terminar. Si tienes dudas, contacta con soporte en la app.')),
    (seed_data.PAYOUT_HELD, 'push'): dict(
        title=('आपके भुगतान रुके हुए हैं', 'మీ చెల్లింపులు నిలిపివేయబడ్డాయి', 'Tus pagos están retenidos'),
        body=('{reason} के लिए {until} तक भुगतान रुके हैं। आपकी कमाई सुरक्षित है।',
              '{reason} కారణంగా {until} వరకు చెల్లింపులు నిలిచాయి. మీ సంపాదన సురక్షితం.',
              'Pagos retenidos hasta el {until} por {reason}. Tus ganancias están seguras.')),
    (seed_data.DOCUMENT_EXPIRING, 'in_app'): dict(
        title=('{document}: {date} को समाप्त', '{document}: {date}న గడువు ముగుస్తుంది', '{document} vence el {date}'),
        body=('आपका {document} {days} दिन में, {date} को समाप्त होगा। उसके बाद भी गाड़ी चलाने के लिए '
              'Documents में नया अपलोड करें।',
              'మీ {document} {days} రోజుల్లో, {date}న ముగుస్తుంది. ఆ తర్వాత కూడా నడపడానికి '
              'Documentsలో కొత్తది అప్‌లోడ్ చేయండి.',
              'Tu {document} vence en {days} días, el {date}. Sube el renovado en Documentos para seguir '
              'conduciendo después.')),
    (seed_data.DOCUMENT_EXPIRING, 'push'): dict(
        title=('{document}: {date} को समाप्त', '{document}: {date}న గడువు ముగుస్తుంది', '{document} vence el {date}'),
        body=('{days} दिन बाकी: गाड़ी चलाते रहने के लिए Documents में नया {document} अपलोड करें।',
              '{days} రోజులు మిగిలాయి: నడపడం కొనసాగించడానికి Documentsలో కొత్త {document} అప్‌లోడ్ చేయండి.',
              'Quedan {days} días: sube el {document} renovado en Documentos para seguir conduciendo.')),
}

for (_key, _channel), _words in _TEMPLATE_WORDS.items():
    for _field, (_hi, _te, _es) in _words.items():
        COPY[f'tpl.{_key}.{_channel}.{_field}'] = _t(seed_data.COPY[(_key, _channel)][_field], _hi, _te, _es)

#: Families whose stored or already-built English `localize` may recognise and translate.
_MATCHABLE = ('value.', 'fee.', 'note.', 'extra.', 'payout.', 'claim.', 'reason.', 'invoice.')
_FIELD = re.compile(r'\{(\w+)\}')


def language_for(phone, preferred):
    """The language to write in: the saved choice if the account's market offers it, else English."""
    found = country_of_phone(phone)
    allowed = _BY_COUNTRY.get(found.code if found else None, _ELSEWHERE)
    return preferred if preferred in allowed else 'en'


def language_of(user):
    preference = getattr(user, 'preference', None)
    return language_for(getattr(user, 'phone_number', None), getattr(preference, 'preferred_language', None))


def text(key, lang, **fields):
    words = COPY[key]
    return words.get(lang, words['en']).format(**fields)


@lru_cache(maxsize=1)
def _patterns():
    """(regex, key) for the matchable English: the cap suffix first, then the most literal words."""
    out = []
    for key, words in COPY.items():
        if not key.startswith(_MATCHABLE):
            continue
        parts = _FIELD.split(words['en'])
        regex = ''.join(f'(?P<{p}>.+?)' if i % 2 else re.escape(p) for i, p in enumerate(parts))
        out.append((len(''.join(parts[::2])), re.compile(f'^{regex}$', re.DOTALL), key))
    return [(regex, key) for _, regex, key in sorted(out, key=lambda x: (x[2] != 'fee.cap', -x[0]))]


def localize(english, lang):
    """`english`, as this server wrote it, in `lang`; anything unrecognised comes back unchanged."""
    if lang == 'en' or not english or not isinstance(english, str):
        return english
    for regex, key in _patterns():
        match = regex.match(english)
        if match:
            return text(key, lang, **{k: localize(v, lang) for k, v in match.groupdict().items()})
    return english
