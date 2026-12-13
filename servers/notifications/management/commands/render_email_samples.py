"""Render every transactional email for a sample India and US recipient (invented data, never a
real user) to <key>.<market>[.<lang>].html/.txt, entity footer included: for screenshots, and for
sending samples to a test inbox on QA. Sends nothing."""

from pathlib import Path

from django.core.management.base import BaseCommand

from base.auth_email import with_entity_footer
from base.emails.catalog import CATALOG
from base.emails.render import render
from base.emails.strings import LANGUAGES


class Command(BaseCommand):
    help = 'Render every email template for sample IN and US recipients into --out.'

    def add_arguments(self, parser):
        parser.add_argument('--out', required=True)
        parser.add_argument('--language', default='en', choices=LANGUAGES + ('all',))

    def handle(self, *args, out, language, **options):
        folder = Path(out)
        folder.mkdir(parents=True, exist_ok=True)
        languages = LANGUAGES if language == 'all' else (language,)
        count = 0
        for key, spec in sorted(CATALOG.items()):
            for market in ('IN', 'US'):
                for lang in languages:
                    r = render(key, country=market, language=lang, facts=spec.sample(market))
                    text, html = with_entity_footer(r.text, r.html, market)
                    stem = f'{key}.{market.lower()}' + ('' if lang == 'en' else f'.{lang}')
                    (folder / f'{stem}.html').write_text(html, encoding='utf-8')
                    (folder / f'{stem}.txt').write_text(f'Subject: {r.subject}\n\n{text}', encoding='utf-8')
                    count += 1
        self.stdout.write(f'Rendered {count} emails into {folder}')
