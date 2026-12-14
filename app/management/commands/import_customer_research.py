"""Import the customer's local catalogue into the tracker database.

By default this command only plans and reports changes. Pass ``--apply`` to
write to the database. It never makes network requests.
"""

import csv
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.marker_constants import MARKER_MANUFACTURERS
from app.models import ColoringBook, ColoringPage, Marker, MarkerSet, ReferencePagePalette


GENERIC_TITLE_WORDS = {
    'au', 'aux', 'book', 'coloriage', 'coloriages', 'coloring', 'de', 'des', 'disney',
    'du', 'et', 'la', 'le', 'les', 'livre', 'mystere', 'mysteres', 'numero', 'the', 'tome',
}
PAGE_LABEL_RE = re.compile(r'^\s*(\d+)\s*(?:[-–—]\s*(\d+)\s*)?$')
MANUFACTURER_CODE_BY_LABEL = {label.casefold(): code for code, label in MARKER_MANUFACTURERS}


def normalize_title(value):
    value = unicodedata.normalize('NFKD', str(value or ''))
    value = ''.join(char for char in value if not unicodedata.combining(char)).casefold()
    return ' '.join(re.findall(r'[^\W_]+', value, flags=re.UNICODE))


def core_title(value):
    return tuple(sorted({word for word in normalize_title(value).split() if word not in GENERIC_TITLE_WORDS}))


def safe_data_file(root, relative):
    if not relative:
        return None
    path = (root / str(relative)).resolve()
    if not path.is_relative_to(root.resolve()):
        raise CommandError(f'Путь файла выходит за папку исследования: {relative}')
    return path if path.is_file() else None


def sha256_path(path):
    if not path:
        return None
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_field_file(field_file):
    if not field_file:
        return None
    digest = hashlib.sha256()
    opened = False
    try:
        field_file.open('rb')
        opened = True
        for chunk in iter(lambda: field_file.read(1024 * 1024), b''):
            digest.update(chunk)
    except (OSError, ValueError):
        return None
    finally:
        if opened:
            try:
                field_file.close()
            except (OSError, ValueError):
                pass
    return digest.hexdigest()


def parse_page_labels(labels):
    pages = []
    for raw in labels or []:
        match = PAGE_LABEL_RE.fullmatch(str(raw))
        if not match:
            raise ValueError(f'Неподдерживаемая метка страницы: {raw!r}')
        number = int(match.group(1))
        spread_end = int(match.group(2)) if match.group(2) else None
        if number < 1 or (spread_end is not None and spread_end <= number):
            raise ValueError(f'Неверный номер или разворот: {raw!r}')
        pages.append({'number': number, 'spread_end': spread_end, 'title': ''})
    pages.sort(key=lambda item: item['number'])
    previous_end = 0
    for page in pages:
        if page['number'] <= previous_end:
            raise ValueError(f"Метки страниц пересекаются на странице {page['number']}.")
        previous_end = page['spread_end'] or page['number']
    return pages


def physical_page_count(pages):
    return sum((page['spread_end'] - page['number'] + 1) if page['spread_end'] else 1 for page in pages)


def canonical_shade(shade):
    if not isinstance(shade, dict):
        return None
    return {
        'brand': str(shade.get('brand_name') or ''),
        'number': str(shade.get('number') or ''),
        'name': str(shade.get('name') or ''),
        'hex': str(shade.get('hex') or '').upper(),
        'status': str(shade.get('status') or ''),
    }


def canonical_legend(raw):
    data = raw.get('data') if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        return None
    status = str(data.get('status') or '').lower()
    if status not in (ReferencePagePalette.STATUS_ACCEPTED, ReferencePagePalette.STATUS_DRAFT):
        return None
    cells = []
    for cell in data.get('cells') or []:
        if not isinstance(cell, dict) or not str(cell.get('symbol') or '').strip():
            continue
        top = canonical_shade(cell.get('top_shade'))
        choices = [
            shade
            for shade in (canonical_shade(choice.get('shade')) for choice in cell.get('choices') or [])
            if shade
        ]
        cells.append({
            'symbol': str(cell.get('symbol'))[:32],
            'position': int(cell.get('position') or 0),
            'hex': str(cell.get('hex') or '').upper(),
            'top_shade': top,
            'alternatives': choices,
            'admin_edited': bool(cell.get('admin_edited')),
        })
    if not cells:
        return None
    return {
        'status': status,
        'source': str(data.get('source') or '')[:32],
        'cells': cells,
    }


class Command(BaseCommand):
    help = 'Проверить или импортировать локальные книги, страницы, легенды и каталог маркеров заказчика.'

    def add_arguments(self, parser):
        parser.add_argument('--research-dir', required=True, help='Корень локальной папки coloring-codesbot-research.')
        parser.add_argument('--kind', choices=('all', 'books', 'markers', 'legends'), default='all')
        parser.add_argument('--mapping-file', help='CSV ручного сопоставления: tome_id,existing_book_id (или new).')
        parser.add_argument('--report-file', default='/tmp/customer-research-import-report.json')
        parser.add_argument('--apply', action='store_true', help='Выполнить запись в текущую базу данных.')

    def handle(self, *args, **options):
        root = Path(options['research_dir']).resolve()
        catalog_dir = root / 'catalog'
        if not catalog_dir.is_dir():
            raise CommandError(f'Не найдена папка каталога: {catalog_dir}')
        try:
            books = self.load_books(catalog_dir)
            mappings = self.load_mappings(options.get('mapping_file'))
            plans = self.plan_book_matches(books, mappings)
        except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
            raise CommandError(f'Не удалось разобрать локальные данные: {exc}') from exc

        summary = {'mode': 'apply' if options['apply'] else 'dry-run', 'books': {}, 'markers': {}, 'legends': {}}
        if options['kind'] in ('all', 'books'):
            summary['books'] = self.book_summary(plans)
            self.preflight_book_summary = summary['books']
        if options['kind'] in ('all', 'markers'):
            summary['markers'] = self.marker_summary(catalog_dir)
        if options['kind'] in ('all', 'legends'):
            summary['legends'] = self.legend_summary(catalog_dir, books, plans)
            if not hasattr(self, 'preflight_book_summary'):
                self.preflight_book_summary = self.book_summary(plans)

        if options['apply']:
            with transaction.atomic():
                book_ids = {}
                if options['kind'] in ('all', 'books', 'legends'):
                    book_ids = self.apply_books(plans)
                if options['kind'] in ('all', 'markers'):
                    summary['markers'] = self.apply_markers(catalog_dir)
                if options['kind'] in ('all', 'legends'):
                    summary['legends'] = self.apply_legends(catalog_dir, books, plans, book_ids)
                summary['books'] = self.applied_book_summary

        report_file = Path(options['report_file']).resolve()
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
        self.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2))
        self.stdout.write(self.style.SUCCESS(f"Отчёт: {report_file}"))

    def load_books(self, catalog_dir):
        cards = json.loads((catalog_dir / 'catalog-cards-full.json').read_text(encoding='utf-8'))
        layouts = json.loads((catalog_dir / 'tome-page-layouts.json').read_text(encoding='utf-8'))
        originals = json.loads((catalog_dir / 'poster-originals-manifest.json').read_text(encoding='utf-8'))
        previews = json.loads((catalog_dir / 'poster-manifest.json').read_text(encoding='utf-8'))
        layout_by_id = {int(item['tomeId']): item for item in layouts}
        original_by_id = {int(item['tomeId']): item for item in originals}
        preview_by_id = {int(item['tomeId']): item for item in previews}
        result = []
        for card in cards:
            source_id = int(card['tomeId'])
            layout = layout_by_id.get(source_id)
            if not layout:
                raise ValueError(f'Для книги {card["title"]!r} нет раскладки страниц.')
            variants = layout.get('variants') or []
            if not variants:
                raise ValueError(f'У книги {card["title"]!r} нет вариантов раскладки.')
            parsed_variants = [
                {
                    'name': str(variant.get('name') or ''),
                    'pages': parse_page_labels(variant.get('pageLabels')),
                }
                for variant in variants
            ]
            original = original_by_id.get(source_id) or {}
            preview = preview_by_id.get(source_id) or {}
            original_path = None
            if original.get('status') == 'downloaded':
                original_path = safe_data_file(catalog_dir, original.get('posterOriginalLocalPath') or original.get('file'))
            preview_path = safe_data_file(catalog_dir, preview.get('coverLocalPath'))
            result.append({
                'source_id': source_id,
                'title': str(card['title']).strip(),
                'page_count': int(card.get('pageCount') or card.get('pages') or 0),
                'pages': parsed_variants[0]['pages'],
                'layout_variants': parsed_variants,
                'variants': len(variants),
                'variant_name': parsed_variants[0]['name'],
                'variant_selection': {
                    'selected': parsed_variants[0]['name'],
                    'reason': 'Для новой или неразрешённой книги выбран первый вариант.',
                    'range_matches': [],
                    'ambiguous': len(parsed_variants) > 1,
                },
                'original_cover': original_path,
                'preview_cover': preview_path,
            })
        return result

    def load_mappings(self, mapping_file):
        if not mapping_file:
            return {}
        mappings = {}
        with Path(mapping_file).open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            if not {'tome_id', 'existing_book_id'} <= set(reader.fieldnames or []):
                raise ValueError('CSV сопоставлений должен содержать столбцы tome_id,existing_book_id.')
            for row in reader:
                source_id = int(row['tome_id'])
                target = str(row['existing_book_id']).strip().lower()
                if not target:
                    raise ValueError(f'Для tome_id={source_id} не указано решение (ID книги или new).')
                if target != 'new':
                    target = int(target)
                mappings[source_id] = target
        return mappings

    def plan_book_matches(self, books, mappings):
        existing = list(
            ColoringBook.objects.filter(owner__isnull=True).prefetch_related('pages').order_by('pk')
        )
        records = []
        for item in books:
            item['title_key'] = normalize_title(item['title'])
            item['core_key'] = core_title(item['title'])
            records.append(item)
        source_core_page_counts = Counter(
            (item['core_key'], item['page_count']) for item in records if item['core_key']
        )
        existing_data = []
        for book in existing:
            pages = list(book.pages.all())
            existing_data.append({
                'book': book,
                'title_key': normalize_title(book.title),
                'core_key': core_title(book.title),
                'page_count': sum(page.page_count for page in pages),
                'page_ranges': {(page.number, page.spread_end) for page in pages},
                'cover_sha256s': set(),
                'cover_hash_loaded': False,
            })
        plan = []
        used_target_ids = set()
        for item in records:
            explicit = mappings.get(item['source_id'])
            exact = [row for row in existing_data if row['title_key'] == item['title_key']]
            core = [row for row in existing_data if item['core_key'] and row['core_key'] == item['core_key']]
            selected = None
            action = 'create'
            reason = 'Совпадений по названию в каталоге нет.'
            if explicit == 'new':
                source_cover = item['preview_cover'] or item['original_cover']
                source_cover_hash = sha256_path(source_cover)
                same_cover = []
                if source_cover_hash:
                    for row in existing_data:
                        if not row['cover_hash_loaded']:
                            row['cover_sha256s'] = {
                                digest
                                for digest in (
                                    sha256_field_file(row['book'].cover),
                                    sha256_field_file(row['book'].cover_original),
                                )
                                if digest
                            }
                            row['cover_hash_loaded'] = True
                        if source_cover_hash in row['cover_sha256s']:
                            same_cover.append(row)
                if len(same_cover) == 1:
                    selected = same_cover[0]
                    if selected['book'].pk in used_target_ids:
                        selected = None
                        action = 'conflict'
                        reason = 'Эта обложка уже сопоставлена другой записи заказчика.'
                    else:
                        action = 'match'
                        reason = 'Повторный импорт: найден каталоговый оригинал с тем же SHA-256 обложки.'
                elif len(same_cover) > 1:
                    action = 'conflict'
                    reason = 'Одинаковый SHA-256 обложки найден у нескольких книг; требуется ручная сверка.'
                else:
                    reason = 'Создание указано в mapping-файле; при повторном запуске ищется точное совпадение SHA-256 обложки.'
            elif isinstance(explicit, int):
                selected = next((row for row in existing_data if row['book'].pk == explicit), None)
                if not selected:
                    action, reason = 'conflict', f'В mapping-файле указан несуществующий book_id={explicit}.'
                elif selected['book'].pk in used_target_ids:
                    action, reason = 'conflict', f'Книга book_id={explicit} уже сопоставлена другой записи заказчика.'
                else:
                    action, reason = 'match', 'Ручное сопоставление из mapping-файла.'
            elif item['core_key'] and source_core_page_counts[(item['core_key'], item['page_count'])] > 1:
                action = 'conflict'
                reason = 'В заказчицком каталоге есть ещё книга с тем же названием и числом страниц.'
            else:
                exact_valid = [row for row in exact if row['page_count'] in (0, item['page_count'])]
                if len(exact_valid) == 1 and len(exact) == 1:
                    selected = exact_valid[0]
                    action, reason = 'match', 'Однозначное точное название и совпадающее число физических страниц.'
                else:
                    core_valid = [row for row in core if row['page_count'] == item['page_count']]
                    if (
                        len(core_valid) == 1
                        and len(core) == 1
                    ):
                        selected = core_valid[0]
                        action, reason = 'match', 'Уникальное основное название и совпадающее число физических страниц.'
                    elif exact or core:
                        action = 'conflict'
                        reason = 'Есть похожая книга, но название, число страниц или издание требует ручной сверки.'
            if selected:
                if selected['book'].pk in used_target_ids:
                    duplicate_id = selected['book'].pk
                    selected = None
                    action = 'conflict'
                    reason = f'Книга book_id={duplicate_id} уже сопоставлена другой записи заказчика.'
                else:
                    used_target_ids.add(selected['book'].pk)
                    self.select_compatible_layout(item, selected)
            target = selected['book'] if selected else None
            if action == 'create' and not item['title']:
                action, reason = 'conflict', 'Пустое название книги.'
            cover = item['preview_cover'] or item['original_cover']
            plan.append({
                'item': item,
                'action': action,
                'reason': reason,
                'book': target,
                'candidate_ids': sorted({row['book'].pk for row in exact + core}),
                'candidate_titles': sorted({row['book'].title for row in exact + core}),
                'cover': cover,
                'cover_kind': 'preview' if item['preview_cover'] else 'original' if item['original_cover'] else 'missing',
            })
        return plan

    def select_compatible_layout(self, item, existing_book):
        """Prefer the source layout whose ranges match the existing catalogue book."""
        variants = item.get('layout_variants') or []
        existing_ranges = existing_book['page_ranges']
        scores = [
            {
                'name': variant['name'],
                'exact_range_matches': len(
                    {(page['number'], page['spread_end']) for page in variant['pages']}
                    & existing_ranges
                ),
                'source_range_count': len(variant['pages']),
            }
            for variant in variants
        ]
        if not variants:
            return
        best_score = max(score['exact_range_matches'] for score in scores)
        best_indices = [
            index for index, score in enumerate(scores)
            if score['exact_range_matches'] == best_score
        ]
        if best_score and len(best_indices) == 1:
            selected_variant = variants[best_indices[0]]
            item['pages'] = selected_variant['pages']
            item['variant_name'] = selected_variant['name']
            item['variant_selection'] = {
                'selected': selected_variant['name'],
                'reason': 'Выбран вариант с наибольшим совпадением диапазонов с существующими страницами книги.',
                'range_matches': scores,
                'ambiguous': False,
            }
            return
        item['variant_selection'] = {
            'selected': variants[0]['name'],
            'reason': 'Совместимый вариант нельзя выбрать однозначно; оставлен первый для ручной проверки.',
            'range_matches': scores,
            'ambiguous': len(variants) > 1,
        }

    def book_summary(self, plan):
        counts = Counter(row['action'] for row in plan)
        layout_mismatches = [
            {
                'tome_id': row['item']['source_id'],
                'title': row['item']['title'],
                'declared_physical_pages': row['item']['page_count'],
                'layout_physical_pages': physical_page_count(row['item']['pages']),
            }
            for row in plan
            if physical_page_count(row['item']['pages']) != row['item']['page_count']
        ]
        return {
            'total': len(plan),
            'match_existing': counts['match'],
            'create': counts['create'],
            'manual_review': counts['conflict'],
            'cover_original': sum(row['cover_kind'] == 'original' for row in plan),
            'cover_preview': sum(row['cover_kind'] == 'preview' for row in plan),
            'cover_missing': sum(row['cover_kind'] == 'missing' for row in plan),
            'variant_review': sum(
                row['item']['variant_selection']['ambiguous'] for row in plan
            ),
            'variant_selection': [
                {
                    'tome_id': row['item']['source_id'],
                    'title': row['item']['title'],
                    **row['item']['variant_selection'],
                }
                for row in plan
                if row['item']['variants'] > 1
            ],
            'pages_in_source': sum(len(row['item']['pages']) for row in plan),
            'physical_pages_in_source': sum(physical_page_count(row['item']['pages']) for row in plan),
            'layout_count_mismatches': layout_mismatches,
            'conflicts': [self.plan_entry(row) for row in plan if row['action'] == 'conflict'],
            'page_merge_preview': self.page_merge_preview(plan),
        }

    def page_merge_preview(self, plan):
        preserved = created = conflicts = 0
        conflict_books = []
        conflict_details = []
        new_page_details = []
        for row in plan:
            book = row['book']
            if row['action'] == 'conflict' or not book:
                continue
            existing = list(book.pages.order_by('number'))
            occupied = [
                (page.number, page.spread_end or page.number)
                for page in existing
            ]
            book_conflict_details = []
            book_created = book_preserved = 0
            for payload in row['item']['pages']:
                number = payload['number']
                spread_end = payload['spread_end']
                end = spread_end or number
                same_start = next((page for page in existing if page.number == number), None)
                if same_start:
                    book_preserved += 1
                    if same_start.spread_end != spread_end:
                        book_conflict_details.append({
                            'tome_id': row['item']['source_id'],
                            'page_number': number,
                            'reason': 'same_start_different_spread',
                            'existing_spread_end': same_start.spread_end,
                            'incoming_spread_end': spread_end,
                        })
                    continue
                overlap = next(
                    (
                        (old_start, old_end)
                        for old_start, old_end in occupied
                        if number <= old_end and end >= old_start
                    ),
                    None,
                )
                if overlap:
                    book_conflict_details.append({
                        'tome_id': row['item']['source_id'],
                        'page_number': number,
                        'spread_end': spread_end,
                        'reason': 'overlaps_existing_or_incoming',
                        'existing_range': [overlap[0], overlap[1]],
                    })
                    continue
                book_created += 1
                occupied.append((number, end))
                new_page_details.append({
                    'tome_id': row['item']['source_id'],
                    'title': row['item']['title'],
                    'existing_book_id': book.pk,
                    'page_number': number,
                    'spread_end': spread_end,
                })
            preserved += book_preserved
            created += book_created
            conflicts += len(book_conflict_details)
            if book_conflict_details:
                conflict_books.append({
                    'tome_id': row['item']['source_id'],
                    'title': row['item']['title'],
                    'existing_book_id': book.pk,
                    'conflict_count': len(book_conflict_details),
                    'details': book_conflict_details,
                })
                conflict_details.extend(book_conflict_details)
        return {
            'existing_books': sum(bool(row['book']) and row['action'] != 'conflict' for row in plan),
            'existing_page_rows_preserved': preserved,
            'new_page_rows_to_add': created,
            'new_page_details': new_page_details,
            'page_conflicts_to_skip': conflicts,
            'books_with_page_conflicts': conflict_books,
            'page_conflict_details': conflict_details,
        }

    def plan_entry(self, row):
        item = row['item']
        return {
            'tome_id': item['source_id'],
            'title': item['title'],
            'action': row['action'],
            'reason': row['reason'],
            'existing_book_id': row['book'].pk if row['book'] else None,
            'candidate_ids': row['candidate_ids'],
            'candidate_titles': row['candidate_titles'],
            'customer_page_count': item['page_count'],
            'layout_pages': len(item['pages']),
            'layout_physical_pages': physical_page_count(item['pages']),
            'cover_kind': row['cover_kind'],
            'variant_count': item['variants'],
            'variant_selection': item['variant_selection'],
        }

    def apply_books(self, plan):
        created_books = matched_books = pages_created = pages_preserved = page_conflicts = 0
        covers_added = covers_database_original = covers_original = covers_preview = 0
        page_conflict_details = []
        source_to_book = {}
        for row in plan:
            if row['action'] == 'conflict':
                continue
            item = row['item']
            book = row['book']
            if book:
                matched_books += 1
            else:
                book = ColoringBook.objects.create(title=item['title'], is_published=True)
                created_books += 1
            source_to_book[item['source_id']] = book
            existing = list(book.pages.order_by('number'))
            occupied = [(page.number, page.spread_end or page.number, page) for page in existing]
            to_create = []
            for payload in item['pages']:
                number = payload['number']
                end = payload['spread_end'] or number
                same_start = next((page for page in existing if page.number == number), None)
                if same_start:
                    pages_preserved += 1
                    if same_start.spread_end != payload['spread_end']:
                        page_conflicts += 1
                        page_conflict_details.append({
                            'tome_id': item['source_id'],
                            'title': item['title'],
                            'book_id': book.pk,
                            'page_number': number,
                            'existing_spread_end': same_start.spread_end,
                            'incoming_spread_end': payload['spread_end'],
                        })
                    continue
                overlaps = any(number <= old_end and end >= old_start for old_start, old_end, _ in occupied)
                if overlaps:
                    page_conflicts += 1
                    page_conflict_details.append({
                        'tome_id': item['source_id'],
                        'title': item['title'],
                        'book_id': book.pk,
                        'page_number': number,
                        'incoming_spread_end': payload['spread_end'],
                    })
                    continue
                to_create.append(ColoringPage(book=book, **payload))
                occupied.append((number, end, None))
            if to_create:
                ColoringPage.objects.bulk_create(to_create)
                pages_created += len(to_create)
            if not book.cover:
                if book.cover_original:
                    cover_path = Path(book.cover_original.name)
                    with book.cover_original.open('rb') as source:
                        book.cover.save(cover_path.name, File(source), save=False)
                    book.save()
                    covers_added += 1
                    covers_database_original += 1
                elif row['cover']:
                    cover_path = row['cover']
                    stem = re.sub(r'[^a-zA-Z0-9_-]+', '-', normalize_title(item['title'])).strip('-')[:70] or 'book-cover'
                    filename = f'{stem}{cover_path.suffix.lower()}'
                    with cover_path.open('rb') as source:
                        book.cover.save(filename, File(source), save=False)
                    if row['cover_kind'] == 'original':
                        with cover_path.open('rb') as source:
                            book.cover_original.save(filename, File(source), save=False)
                    book.save()
                    covers_added += 1
                    covers_original += row['cover_kind'] == 'original'
                    covers_preview += row['cover_kind'] == 'preview'
        preflight = (
            self.preflight_book_summary
            if hasattr(self, 'preflight_book_summary')
            else self.book_summary(plan)
        )
        self.applied_book_summary = dict(preflight)
        self.applied_book_summary.update({
            'books_created': created_books,
            'existing_books_matched': matched_books,
            'pages_created': pages_created,
            'pages_preserved': pages_preserved,
            'page_conflicts_skipped': page_conflicts,
            'page_conflict_details': page_conflict_details,
            'covers_added': covers_added,
            'covers_database_original_added': covers_database_original,
            'covers_original_added': covers_original,
            'covers_preview_added': covers_preview,
        })
        return source_to_book

    def marker_rows(self, catalog_dir):
        marker_dir = catalog_dir / 'original-page-palettes'
        with (marker_dir / 'brand-index.tsv').open(encoding='utf-8-sig', newline='') as stream:
            brands = list(csv.DictReader(stream, delimiter='\t'))
        with (marker_dir / 'marker-sets.tsv').open(encoding='utf-8-sig', newline='') as stream:
            sets = list(csv.DictReader(stream, delimiter='\t'))
        with (marker_dir / 'shade-index.tsv').open(encoding='utf-8-sig', newline='') as stream:
            shades = list(csv.DictReader(stream, delimiter='\t'))
        brand_by_id = {row['brand_id']: row for row in brands}
        set_names_by_id = {}
        for row in sets:
            set_names_by_id[(row['brand_id'], row['set_id'])] = row['set_name']
        normalized = []
        for shade in shades:
            brand = brand_by_id.get(shade['brand_id'])
            if not brand:
                raise ValueError(f"Нет бренда {shade['brand_id']} для оттенка {shade['number']}.")
            code = MANUFACTURER_CODE_BY_LABEL.get(brand['brand_name'].casefold())
            if not code:
                raise ValueError(f"Бренд {brand['brand_name']!r} отсутствует в marker_constants.py.")
            try:
                shade_ids = json.loads(shade.get('marker_ids') or '[]')
            except json.JSONDecodeError:
                shade_ids = []
            if not isinstance(shade_ids, list):
                shade_ids = [shade_ids] if isinstance(shade_ids, (int, str)) else []
            series = []
            for shade_id in shade_ids:
                name = set_names_by_id.get((shade['brand_id'], str(shade_id)))
                if name and name not in series:
                    series.append(name)
            normalized.append({
                'manufacturer': code,
                'marker_type': 'pen' if brand['kind'] == 'pen' else 'marker',
                'number': str(shade['number']).strip().upper(),
                'series': ', '.join(series)[:128],
                'shade_name': str(shade.get('name') or '')[:128],
                'hex_color': str(shade.get('hex') or '').upper(),
            })
        return brands, sets, normalized

    def marker_summary(self, catalog_dir):
        brands, sets, shades = self.marker_rows(catalog_dir)
        imported_codes = {row['manufacturer'] for row in shades}
        existing_keys = set(
            Marker.objects.filter(manufacturer__in=imported_codes).values_list(
                'manufacturer', 'marker_type', 'number'
            )
        )
        return {
            'brands': len(brands),
            'sets': len(sets),
            'shades': len(shades),
            'new_shade_records': sum(
                (row['manufacturer'], row['marker_type'], row['number']) not in existing_keys
                for row in shades
            ),
        }

    def apply_markers(self, catalog_dir):
        brands, sets, shades = self.marker_rows(catalog_dir)
        existing = {
            (marker.manufacturer, marker.marker_type, marker.number): marker
            for marker in Marker.objects.filter(
                manufacturer__in={row['manufacturer'] for row in shades}
            )
        }
        to_create = []
        to_update = []
        for row in shades:
            key = (row['manufacturer'], row['marker_type'], row['number'])
            marker = existing.get(key)
            if marker is None:
                to_create.append(Marker(**row))
                continue
            changed = False
            for field in ('series', 'shade_name', 'hex_color'):
                if not getattr(marker, field) and row[field]:
                    setattr(marker, field, row[field])
                    changed = True
            if changed:
                to_update.append(marker)
        if to_create:
            Marker.objects.bulk_create(to_create, ignore_conflicts=True, batch_size=500)
        if to_update:
            Marker.objects.bulk_update(to_update, ('series', 'shade_name', 'hex_color', 'updated_at'), batch_size=500)
        set_objects = []
        for row in sets:
            brand = next((item for item in brands if item['brand_id'] == row['brand_id']), None)
            if not brand:
                continue
            code = MANUFACTURER_CODE_BY_LABEL.get(brand['brand_name'].casefold())
            if not code:
                continue
            set_objects.append(MarkerSet(
                manufacturer=code,
                marker_type='pen' if brand['kind'] == 'pen' else 'marker',
                name=str(row['set_name'])[:128],
            ))
        before_set_count = MarkerSet.objects.count()
        if set_objects:
            MarkerSet.objects.bulk_create(set_objects, ignore_conflicts=True, batch_size=500)
        set_rows = MarkerSet.objects.filter(
            manufacturer__in={item.manufacturer for item in set_objects}
        ).values_list('id', 'manufacturer', 'marker_type', 'name')
        set_ids = {(brand, marker_type, name): pk for pk, brand, marker_type, name in set_rows}
        marker_rows = Marker.objects.filter(
            manufacturer__in={row['manufacturer'] for row in shades}
        ).values_list('id', 'manufacturer', 'marker_type', 'number')
        marker_ids = {(brand, marker_type, number): pk for pk, brand, marker_type, number in marker_rows}
        through = MarkerSet.markers.through
        links = []
        for shade in shades:
            marker_id = marker_ids.get((shade['manufacturer'], shade['marker_type'], shade['number']))
            if not marker_id:
                continue
            for name in filter(None, (part.strip() for part in shade['series'].split(','))):
                set_id = set_ids.get((shade['manufacturer'], shade['marker_type'], name))
                if set_id:
                    links.append(through(markerset_id=set_id, marker_id=marker_id))
        if links:
            through.objects.bulk_create(links, ignore_conflicts=True, batch_size=1000)
        current = Marker.objects.filter(manufacturer__in={row['manufacturer'] for row in shades}).count()
        current_set_count = MarkerSet.objects.count()
        return {
            'brands': len(brands),
            'sets': len(sets),
            'shade_records_in_source': len(shades),
            'markers_now_for_imported_brands': current,
            'created': len(to_create),
            'existing_rows_enriched': len(to_update),
            'sets_created': max(0, current_set_count - before_set_count),
            'shade_set_links_processed': len(links),
        }

    def load_legends(self, catalog_dir, books, plan):
        plan_by_source_id = {row['item']['source_id']: row for row in plan}
        legend_root = catalog_dir / 'original-page-palettes' / 'raw'
        legends = []
        for item in books:
            row = plan_by_source_id[item['source_id']]
            if row['action'] == 'conflict':
                continue
            raw_path = legend_root / f"tome-{item['source_id']}.json"
            if not raw_path.is_file():
                continue
            data = json.loads(raw_path.read_text(encoding='utf-8'))
            for wrapped in data.get('pages') or []:
                payload = canonical_legend(wrapped)
                if not payload:
                    continue
                page_data = wrapped.get('data') or {}
                legends.append({
                    'source_id': item['source_id'],
                    'page_number': int(page_data.get('page_number') or 0),
                    'status': payload['status'],
                    'variant_name': item['variant_name'],
                    'source_label': payload['source'],
                    'payload': payload,
                })
        return legends

    def legend_summary(self, catalog_dir, books, plan):
        legends = self.load_legends(catalog_dir, books, plan)
        counts = Counter(row['status'] for row in legends)
        return {
            'accepted': counts[ReferencePagePalette.STATUS_ACCEPTED],
            'draft_nonempty': counts[ReferencePagePalette.STATUS_DRAFT],
            'total_nonempty': len(legends),
            'network_access': False,
            'votes_and_external_ids_removed': True,
        }

    def apply_legends(self, catalog_dir, books, plan, book_ids):
        legends = self.load_legends(catalog_dir, books, plan)
        objects = []
        skipped = 0
        for row in legends:
            book = book_ids.get(row['source_id'])
            if not book or row['page_number'] < 1:
                skipped += 1
                continue
            objects.append(ReferencePagePalette(
                book=book,
                page_number=row['page_number'],
                status=row['status'],
                variant_name=row['variant_name'],
                source_label=row['source_label'],
                payload=row['payload'],
            ))
        book_ids_to_update = {item.book_id for item in objects}
        existing_keys = set(
            ReferencePagePalette.objects.filter(book_id__in=book_ids_to_update).values_list(
                'book_id', 'page_number', 'status', 'variant_name'
            )
        )
        updated = sum(
            (item.book_id, item.page_number, item.status, item.variant_name) in existing_keys
            for item in objects
        )
        ReferencePagePalette.objects.bulk_create(
            objects,
            batch_size=500,
            update_conflicts=True,
            update_fields=('source_label', 'payload', 'updated_at'),
            unique_fields=('book', 'page_number', 'status', 'variant_name'),
        )
        created = len(objects) - updated
        return {
            'source_nonempty_legends': len(legends),
            'created': created,
            'updated_idempotently': updated,
            'skipped_unresolved_book_or_page': skipped,
        }
