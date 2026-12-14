"""Marker brands and types shared by the model, local importer, API and admin."""

MARKER_MANUFACTURERS = (
    ('arrtx', 'Arrtx'),
    ('artly', 'Artly'),
    ('bia_pens', 'BIA Pens'),
    ('borrence', 'Borrence'),
    ('chroma_factory', 'Chroma Factory'),
    ('colorich', 'Colorich'),
    ('crayola', 'Crayola'),
    ('croma', 'Croma'),
    ('denksy', 'Denksy'),
    ('drugoe', 'Другое'),
    ('efimeso', 'Efimeso'),
    ('enmy', 'Enmy'),
    ('fibracolor', 'Fibracolor'),
    ('flysea', 'Flysea'),
    ('grabie', 'Grabie'),
    ('grasp', 'Grasp'),
    ('grasp_pens', 'Grasp Pens'),
    ('guangna', 'GuangNa'),
    ('guangna_120', 'GuangNa 120'),
    ('guangna_morandi', 'GuangNa Morandi'),
    ('guangna_pens', 'GuangNa Pens'),
    ('hdele', 'Hdele'),
    ('infiart', 'Infiart'),
    ('infiart_pens', 'Infiart pens'),
    ('jusart', 'JusArt'),
    ('kasimir', 'Kasimir'),
    ('kingart', 'Kingart'),
    ('laconile', 'Laconile'),
    ('languo', 'Languo'),
    ('languo_pens', 'Languo Pens'),
    ('lyuvie', 'Lyuvie'),
    ('moka', 'Moka'),
    ('moka_pens', 'Moka Pens'),
    ('nicety', 'Nicety'),
    ('noname', 'Noname'),
    ('nusoulra', 'Nusoulra'),
    ('other', 'OTHER'),
    ('pebeo', 'Pebeo'),
    ('posca', 'Posca'),
    ('rosymeng', 'Rosymeng'),
    ('rosymeng_classic', 'Rosymeng Classic'),
    ('rosymeng_pen', 'Rosymeng pen'),
    ('senalier', 'Senalier'),
    ('shands_pens', 'Shands Pens'),
    ('tooli_art', 'Tooli-Art'),
    ('wimi', 'Wimi'),
    ('zhipai', 'Zhipai'),
    ('zibeef', 'Zibeef'),
)

# Kept only so markers saved before manufacturers became mandatory remain readable.
MARKER_LEGACY_MANUFACTURERS = (('unknown', 'Не указан'),)
MARKER_MANUFACTURER_CHOICES = MARKER_MANUFACTURERS + MARKER_LEGACY_MANUFACTURERS
MARKER_MANUFACTURER_CODES = frozenset(code for code, _ in MARKER_MANUFACTURERS)
MARKER_MANUFACTURER_LABELS = dict(MARKER_MANUFACTURER_CHOICES)

MARKER_TYPES = (
    ('marker', 'Маркер'),
    ('pen', 'Ручка'),
)
MARKER_TYPE_CODES = frozenset(code for code, _ in MARKER_TYPES)
MARKER_TYPE_LABELS = dict(MARKER_TYPES)
