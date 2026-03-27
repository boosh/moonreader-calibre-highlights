#!/usr/bin/env python
"""
Import Moon+ Reader highlights into Calibre as inline viewer annotations.

Usage (via calibre-debug):
    calibre-debug -e import_moonreader.py -- --mrexpt highlights.mrexpt --library ~/Calibre\ Library --title "Book Title"
    calibre-debug -e import_moonreader.py -- --mrexpt-dir ~/exports/ --library ~/Calibre\ Library
    calibre-debug -e import_moonreader.py -- --mrstd backup.mrstd --library ~/Calibre\ Library
"""

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from bisect import bisect_right
from collections import namedtuple
from datetime import datetime, timezone

from lxml import etree

# Calibre imports — available when run via calibre-debug
from calibre.library import db as libdb


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

Highlight = namedtuple('Highlight', [
    'id', 'book_title', 'filepath', 'spine_index',
    'byte_offset', 'text_length', 'color_int', 'timestamp_ms',
    'note', 'text',
])

TextMapEntry = namedtuple('TextMapEntry', ['flat_offset', 'node', 'node_offset', 'node_length'])

MatchedHighlight = namedtuple('MatchedHighlight', [
    'highlight', 'spine_index', 'spine_name',
    'start_cfi', 'end_cfi',
])


# ---------------------------------------------------------------------------
# .mrexpt parser
# ---------------------------------------------------------------------------

def parse_mrexpt(filepath):
    """Parse a .mrexpt file into a list of Highlight records."""
    with open(filepath, 'r', encoding='utf-8') as f:
        content = f.read()

    # Split on '#' delimiter — first block is the header
    blocks = content.split('#')
    if not blocks:
        return []

    highlights = []
    for block in blocks[1:]:  # skip header
        lines = block.strip().split('\n')
        if len(lines) < 16:
            continue

        highlight_id = lines[0].strip()
        book_title = lines[1].strip()
        filepath_orig = lines[2].strip()
        # lines[3] = lowercase filepath
        spine_index = int(lines[4].strip()) if lines[4].strip().lstrip('-').isdigit() else 0
        # lines[5] = unknown (always 0)
        byte_offset = int(lines[6].strip()) if lines[6].strip().isdigit() else 0
        text_length = int(lines[7].strip()) if lines[7].strip().isdigit() else 0
        color_int = int(lines[8].strip()) if lines[8].strip().lstrip('-').isdigit() else 0
        timestamp_ms = int(lines[9].strip()) if lines[9].strip().isdigit() else 0

        # Lines 10-11 are note lines (may be empty)
        note_line_1 = lines[10].strip()
        note_line_2 = lines[11].strip()
        note = '\n'.join(filter(None, [note_line_1, note_line_2]))

        # Line 12 is the highlighted text
        text = lines[12].strip() if len(lines) > 12 else ''

        # Skip bookmarks (length 0) and empty highlights
        if text_length == 0 or not text:
            continue

        highlights.append(Highlight(
            id=highlight_id,
            book_title=book_title,
            filepath=filepath_orig,
            spine_index=spine_index,
            byte_offset=byte_offset,
            text_length=text_length,
            color_int=color_int,
            timestamp_ms=timestamp_ms,
            note=note,
            text=text,
        ))

    return highlights


def get_book_title_from_mrexpt(filepath):
    """Extract the book title from the first highlight in a .mrexpt file."""
    with open(filepath, 'r', encoding='utf-8') as f:
        content = f.read()

    blocks = content.split('#')
    for block in blocks[1:]:
        lines = block.strip().split('\n')
        if len(lines) >= 2:
            return lines[1].strip()
    return None


# ---------------------------------------------------------------------------
# .mrstd parser (full Moon+ Reader backup)
# ---------------------------------------------------------------------------

def _find_db_tag_number(names_list_text):
    """
    Parse the _names.list manifest to find the tag number for mrbooks.db.

    The manifest is a line-per-entry file. Tag numbers are assigned sequentially
    starting at 1, matching the order of entries.
    """
    for i, line in enumerate(names_list_text.strip().splitlines(), start=1):
        if line.strip().endswith('mrbooks.db'):
            return i
    return None


def parse_mrstd(filepath):
    """
    Parse a .mrstd backup file and extract all highlights.

    A .mrstd file is a zip archive containing Moon+ Reader's internal data.
    Highlights are stored in mrbooks.db (SQLite), identified via _names.list.

    Returns:
        dict[str, list[Highlight]]: highlights grouped by book title.
    """
    with zipfile.ZipFile(filepath, 'r') as zf:
        # Read the manifest to find which tag number is mrbooks.db
        names_list = zf.read('com.flyersoft.moonreader/_names.list').decode('utf-8')
        tag_num = _find_db_tag_number(names_list)
        if tag_num is None:
            print('  Error: mrbooks.db not found in .mrstd manifest.', file=sys.stderr)
            return {}

        # Extract the SQLite DB to a temp file (sqlite3 needs a real file path)
        db_bytes = zf.read(f'com.flyersoft.moonreader/{tag_num}.tag')

    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp:
        tmp.write(db_bytes)
        tmp_path = tmp.name

    try:
        conn = sqlite3.connect(tmp_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            'SELECT _id, book, filename, lastChapter, lastSplitIndex, '
            'lastPosition, highlightLength, highlightColor, time, '
            'note, original '
            'FROM notes '
            'WHERE highlightLength > 0 AND original IS NOT NULL AND original != ""'
        )

        highlights_by_book = {}
        for row in cursor:
            h = Highlight(
                id=str(row['_id']),
                book_title=row['book'],
                filepath=row['filename'],
                spine_index=row['lastChapter'] or 0,
                byte_offset=row['lastPosition'] or 0,
                text_length=row['highlightLength'] or 0,
                color_int=row['highlightColor'] or 0,
                timestamp_ms=row['time'] or 0,
                note=row['note'] or '',
                text=row['original'],
            )
            highlights_by_book.setdefault(h.book_title, []).append(h)

        conn.close()
    finally:
        os.unlink(tmp_path)

    return highlights_by_book


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------

def normalise_text(text):
    """Normalise text for matching: strip HTML tags, collapse whitespace."""
    # Replace <BR> tags with spaces
    text = re.sub(r'<BR\s*/?>', ' ', text, flags=re.IGNORECASE)
    # Remove any other HTML tags
    text = re.sub(r'<[^>]+>', '', text)
    # Collapse whitespace
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


# ---------------------------------------------------------------------------
# Flattened text map builder
# ---------------------------------------------------------------------------

def _strip_ns(root):
    """Remove XML namespace prefixes from tag names so CFI paths are clean."""
    for el in root.iter():
        if isinstance(el.tag, str) and '{' in el.tag:
            el.tag = el.tag.split('}', 1)[1]


def build_text_map(xhtml_bytes):
    """
    Parse XHTML content, walk the DOM, build a flattened text representation.

    Uses lxml XML parser first (preserves exact DOM), falls back to HTMLParser.

    Returns:
        flat_text: str — all text content concatenated
        offset_map: list of TextMapEntry — maps flat offsets back to DOM nodes
        root: etree Element — parsed root for CFI generation
    """
    try:
        root = etree.fromstring(xhtml_bytes)
    except etree.XMLSyntaxError:
        parser = etree.HTMLParser()
        root = etree.fromstring(xhtml_bytes, parser)

    _strip_ns(root)

    flat_text_parts = []
    offset_map = []
    current_offset = 0

    def walk(node):
        nonlocal current_offset

        # Text content of this node (before children)
        if node.text:
            text = node.text
            offset_map.append(TextMapEntry(
                flat_offset=current_offset,
                node=node,
                node_offset=0,  # this is the .text of the element
                node_length=len(text),
            ))
            flat_text_parts.append(text)
            current_offset += len(text)

        # Process children
        for child in node:
            walk(child)

            # Tail text (text after the child element, belonging to parent)
            if child.tail:
                tail = child.tail
                offset_map.append(TextMapEntry(
                    flat_offset=current_offset,
                    node=child,
                    node_offset=-1,  # -1 signals this is .tail, not .text
                    node_length=len(tail),
                ))
                flat_text_parts.append(tail)
                current_offset += len(tail)

    walk(root)

    flat_text = ''.join(flat_text_parts)
    return flat_text, offset_map, root


def flat_offset_to_dom_position(offset, offset_map):
    """
    Convert a flat text offset to a (dom_node, is_tail, char_offset_in_text_segment) tuple.
    
    Returns:
        node: the element containing the text
        is_tail: True if the position is in the node's .tail, False if in .text
        char_offset: character offset within the text segment
    """
    # Binary search for the entry containing this offset
    idx = bisect_right([e.flat_offset for e in offset_map], offset) - 1
    if idx < 0:
        idx = 0

    entry = offset_map[idx]
    char_offset = offset - entry.flat_offset

    is_tail = (entry.node_offset == -1)
    return entry.node, is_tail, char_offset


# ---------------------------------------------------------------------------
# CFI generation — matches Calibre viewer's browser-DOM indexing
# ---------------------------------------------------------------------------

def _lxml_cfi_index(node):
    """
    Compute the EPUB-CFI index of *node* among its parent's children,
    using the browser-DOM-equivalent counting convention:

        index |= 1          # make odd if even (text node slot)
        if element: index += 1  # bump to even (element node slot)

    lxml's element tree doesn't expose inter-element whitespace as separate
    child nodes; instead it stores it as .tail on the preceding element.
    We must treat every non-empty .tail as an implicit text-node sibling
    to replicate what the browser sees.
    """
    parent = node.getparent()
    if parent is None:
        return 2  # document → root element

    index = 0
    # parent.text is the text before the first child element
    if parent.text:
        index |= 1  # make odd (text node)

    for child in parent:
        index |= 1          # ensure odd (text node slot)
        index += 1          # bump to even (element slot)
        if child is node:
            return index
        if child.tail:
            index |= 1      # tail counts as a text node

    return index  # shouldn't get here


def _lxml_tail_cfi_index(node):
    """
    Compute the CFI index of the *tail text* after *node* within node's parent.
    In browser DOM this is the text-node sibling right after the element.
    """
    parent = node.getparent()
    if parent is None:
        return 1

    index = 0
    if parent.text:
        index |= 1

    for child in parent:
        index |= 1
        index += 1          # element
        if child is node:
            index |= 1      # the tail text node right after this element
            return index
        if child.tail:
            index |= 1

    return index


def dom_position_to_cfi(node, is_tail, char_offset, root):
    """
    Convert a DOM position to a CFI string within a single XHTML document.

    Produces paths like ``/2/4/2/1:42`` that match what the Calibre viewer's
    browser-based CFI encoder generates.

    The leading ``/2`` is the document-node → root-element step.
    """
    if is_tail:
        parent = node.getparent()
        if parent is None:
            return '/2/1:0'
        # Path to *parent* element, then the tail-text child index
        tail_idx = _lxml_tail_cfi_index(node)
        target = parent
    else:
        # .text: the text node is the first child (index 1) of this element
        tail_idx = 1
        target = node

    # Build path from target up to (but not including) root
    steps = []
    current = target
    while current is not root and current is not None:
        steps.append(str(_lxml_cfi_index(current)))
        current = current.getparent()

    steps.reverse()

    # Prepend /2 for the document → root-element step
    cfi = '/2/' + '/'.join(steps) + f'/{tail_idx}:{char_offset}'
    return cfi


# ---------------------------------------------------------------------------
# Ordered greedy matcher
# ---------------------------------------------------------------------------

# Module-level verbosity flag, set by CLI
VERBOSE = False


def _make_flexible_pattern(needle_text):
    """
    Build a regex pattern that matches the needle with flexible whitespace.
    Uses \s* (zero or more) because lxml may concatenate text across block
    elements (e.g. </p><p>) with no whitespace in between.
    """
    # Normalise: strip <BR> and other HTML tags, collapse whitespace
    clean = re.sub(r'<BR\s*/?>', ' ', needle_text, flags=re.IGNORECASE)
    clean = re.sub(r'<[^>]+>', '', clean)
    words = clean.split()
    if not words:
        return None
    # Escape each word, allow flexible whitespace (including none) between them
    return r'\s*'.join(re.escape(w) for w in words)


def match_highlights_to_epub(highlights, epub_path):
    """
    Match highlight texts against EPUB content.
    
    Strategy: build flat text for each spine item, then search ALL spine items
    for each highlight (not just the one MoonReader claims). MoonReader's spine
    indices don't map reliably to EPUB spine order.
    
    Highlights are sorted by (spine_index, byte_offset) from the mrexpt to
    preserve reading order, then matched using ordered greedy across the
    entire book.
    """
    from calibre.utils.zipfile import ZipFile

    zf = ZipFile(epub_path, 'r')

    # Parse container.xml to find the OPF
    container_xml = zf.read('META-INF/container.xml')
    container_root = etree.fromstring(container_xml)
    ns = {'c': 'urn:oasis:names:tc:opendocument:xmlns:container'}
    rootfile = container_root.find('.//c:rootfile', ns)
    opf_path = rootfile.get('full-path')
    opf_dir = os.path.dirname(opf_path)

    # Parse OPF for spine
    opf_xml = zf.read(opf_path)
    opf_root = etree.fromstring(opf_xml)
    opf_ns = {'opf': 'http://www.idpf.org/2007/opf'}

    manifest = {}
    for item in opf_root.findall('.//opf:manifest/opf:item', opf_ns):
        manifest[item.get('id')] = item.get('href')

    spine_items = []
    for itemref in opf_root.findall('.//opf:spine/opf:itemref', opf_ns):
        idref = itemref.get('idref')
        if idref in manifest:
            href = manifest[idref]
            full_path = os.path.join(opf_dir, href) if opf_dir else href
            full_path = full_path.replace('\\', '/')
            spine_items.append(full_path)

    # Build text maps for ALL spine items
    spine_data = []  # list of {flat_text, offset_map, root, spine_name, spine_index}
    for idx, spine_path in enumerate(spine_items):
        try:
            xhtml_bytes = zf.read(spine_path)
            flat_text, offset_map, root = build_text_map(xhtml_bytes)
            spine_data.append({
                'flat_text': flat_text,
                'offset_map': offset_map,
                'root': root,
                'spine_name': spine_path,
                'spine_index': idx,
            })
            if VERBOSE:
                print(f'    Spine [{idx}] {spine_path}: {len(flat_text)} chars')
        except (KeyError, etree.Error) as e:
            print(f'  Warning: could not parse spine item {idx} ({spine_path}): {e}',
                  file=sys.stderr)

    # Build TOC map: spine_name -> list of chapter titles
    toc_map = _parse_toc(zf, opf_root, opf_ns, opf_dir, manifest)

    zf.close()

    if not spine_data:
        print('  Error: no spine items could be parsed.', file=sys.stderr)
        return []

    # Sort highlights in reading order using MoonReader's own ordering
    sorted_highlights = sorted(highlights, key=lambda h: (h.spine_index, h.byte_offset))

    matched = []
    unmatched_count = 0

    for h_idx, h in enumerate(sorted_highlights):
        pattern_str = _make_flexible_pattern(h.text)
        if not pattern_str:
            unmatched_count += 1
            continue

        pattern = re.compile(pattern_str, re.DOTALL)
        found = False

        # Independent search: try all spines, starting near MR spine hint
        # Build search order: spine near h.spine_index first, then others
        hint = max(0, min(h.spine_index - 1, len(spine_data) - 1))  # MR offset by ~1
        search_order = list(range(hint, len(spine_data))) + list(range(0, hint))

        for si in search_order:
            sd = spine_data[si]
            m = pattern.search(sd['flat_text'])
            if m is None:
                # Try case-insensitive fallback
                m = re.search(pattern_str, sd['flat_text'], re.DOTALL | re.IGNORECASE)
            if m:
                match_start = m.start()
                match_end = m.end()

                start_node, start_is_tail, start_char = flat_offset_to_dom_position(
                    match_start, sd['offset_map'])
                end_node, end_is_tail, end_char = flat_offset_to_dom_position(
                    match_end, sd['offset_map'])

                start_cfi = dom_position_to_cfi(
                    start_node, start_is_tail, start_char, sd['root'])
                end_cfi = dom_position_to_cfi(
                    end_node, end_is_tail, end_char, sd['root'])

                matched.append(MatchedHighlight(
                    highlight=h,
                    spine_index=sd['spine_index'],
                    spine_name=sd['spine_name'],
                    start_cfi=start_cfi,
                    end_cfi=end_cfi,
                ))

                if VERBOSE:
                    print(f'    [{h_idx+1}/{len(sorted_highlights)}] MATCHED in spine {si} '
                          f'at {match_start}..{match_end}: "{h.text[:50]}..."')

                found = True
                break

        if not found:
            unmatched_count += 1
            if VERBOSE:
                print(f'    [{h_idx+1}/{len(sorted_highlights)}] UNMATCHED: '
                      f'"{h.text[:80]}..."')
                print(f'      Pattern (first 120): {pattern_str[:120]}')
            else:
                print(f'  No match: "{h.text[:60]}..."', file=sys.stderr)

    if unmatched_count:
        print(f'  {unmatched_count} highlight(s) could not be matched.', file=sys.stderr)

    return matched, toc_map


def _parse_toc(zf, opf_root, opf_ns, opf_dir, manifest):
    """
    Parse the EPUB's NCX table of contents to build a map from spine file
    paths to their TOC entry titles.

    Returns:
        dict: {spine_name: [title1, title2, ...]} (hierarchy of titles)
    """
    toc_map = {}

    # Find the NCX file via the spine's toc attribute or manifest
    spine_el = opf_root.find('.//opf:spine', opf_ns)
    ncx_id = spine_el.get('toc') if spine_el is not None else None

    ncx_href = None
    if ncx_id and ncx_id in manifest:
        ncx_href = manifest[ncx_id]
    else:
        # Fallback: look for NCX in manifest by media-type
        for item in opf_root.findall('.//opf:manifest/opf:item', opf_ns):
            if 'ncx' in (item.get('media-type') or '').lower():
                ncx_href = item.get('href')
                break

    if not ncx_href:
        return toc_map

    ncx_path = os.path.join(opf_dir, ncx_href) if opf_dir else ncx_href
    ncx_path = ncx_path.replace('\\', '/')

    try:
        ncx_xml = zf.read(ncx_path)
    except KeyError:
        return toc_map

    ncx_root = etree.fromstring(ncx_xml)
    ncx_ns = {'ncx': 'http://www.daisy.org/z3986/2005/ncx/'}

    def walk_navpoints(parent, ancestors):
        for np in parent.findall('ncx:navPoint', ncx_ns):
            label_el = np.find('ncx:navLabel/ncx:text', ncx_ns)
            content_el = np.find('ncx:content', ncx_ns)
            title = label_el.text.strip() if label_el is not None and label_el.text else ''
            src = content_el.get('src', '') if content_el is not None else ''

            # Strip fragment from src
            src = src.split('#')[0]
            # Make path relative to OPF dir
            full_src = os.path.join(opf_dir, src) if opf_dir else src
            full_src = full_src.replace('\\', '/')

            if title:
                toc_map[full_src] = ancestors + [title]

            walk_navpoints(np, ancestors + [title] if title else ancestors)

    nav_map = ncx_root.find('ncx:navMap', ncx_ns)
    if nav_map is not None:
        walk_navpoints(nav_map, [])

    return toc_map


# ---------------------------------------------------------------------------
# Colour mapping
# ---------------------------------------------------------------------------

# MoonReader colour ints (signed int32, ARGB packed)
# Common values observed:
#   2013265664 = 0x78000F00 ≈ yellow-ish
#   -28160     = 0xFFFF9200 ≈ orange/red
#   1996532479 = 0x76FDBF7F ≈ green/blue

CALIBRE_HIGHLIGHT_STYLES = {
    'yellow': {'kind': 'color', 'type': 'builtin', 'which': 'yellow'},
    'green': {'kind': 'color', 'type': 'builtin', 'which': 'green'},
    'blue': {'kind': 'color', 'type': 'builtin', 'which': 'blue'},
    'red': {'kind': 'color', 'type': 'builtin', 'which': 'red'},
    'purple': {'kind': 'color', 'type': 'builtin', 'which': 'purple'},
    'orange': {
        'kind': 'color', 'type': 'custom',
        'light': '#FF9200', 'dark': '#CC7500',
        'friendly_name': 'Orange highlight',
    },
}


def moonreader_color_to_calibre(color_int):
    """Convert MoonReader colour int to Calibre highlight style dict."""
    # Convert signed int to unsigned for easier analysis
    if color_int < 0:
        color_uint = color_int + (1 << 32)
    else:
        color_uint = color_int

    # Extract RGB components (format is ARGB)
    r = (color_uint >> 16) & 0xFF
    g = (color_uint >> 8) & 0xFF
    b = color_uint & 0xFF

    if r > 200 and g < 100 and b < 100:
        return CALIBRE_HIGHLIGHT_STYLES['red']
    elif r > 200 and g > 100 and g < 170 and b < 100:
        return CALIBRE_HIGHLIGHT_STYLES['orange']
    elif r > 200 and g > 170 and b < 100:
        return CALIBRE_HIGHLIGHT_STYLES['yellow']
    elif g > 200 and r < 100:
        return CALIBRE_HIGHLIGHT_STYLES['green']
    elif b > 200 and r < 100:
        return CALIBRE_HIGHLIGHT_STYLES['blue']
    elif r > 150 and b > 150 and g < 100:
        return CALIBRE_HIGHLIGHT_STYLES['purple']
    else:
        # Default to yellow for any unrecognised colour
        return CALIBRE_HIGHLIGHT_STYLES['yellow']


# ---------------------------------------------------------------------------
# Annotation builder
# ---------------------------------------------------------------------------

def build_annotation(matched_highlight, toc_map=None):
    """Build a Calibre annotation dict from a matched highlight."""
    h = matched_highlight.highlight
    ts = datetime.fromtimestamp(h.timestamp_ms / 1000, tz=timezone.utc).isoformat()

    # Deterministic UUID so re-imports upsert instead of duplicate.
    # Based on the highlight's identity: book, position, and text.
    stable_key = f'{h.book_title}:{h.spine_index}:{h.byte_offset}:{h.text}'
    annot_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, stable_key))

    annot = {
        'uuid': annot_uuid,
        'type': 'highlight',
        'timestamp': ts,
        'start_cfi': matched_highlight.start_cfi,
        'end_cfi': matched_highlight.end_cfi,
        'spine_index': matched_highlight.spine_index,
        'spine_name': matched_highlight.spine_name,
        'highlighted_text': normalise_text(h.text),
        'style': moonreader_color_to_calibre(h.color_int),
    }

    # Add TOC family titles for chapter grouping
    if toc_map and matched_highlight.spine_name in toc_map:
        annot['toc_family_titles'] = toc_map[matched_highlight.spine_name]

    if h.note:
        annot['notes'] = h.note

    return annot


# ---------------------------------------------------------------------------
# Calibre library interaction
# ---------------------------------------------------------------------------

def find_book_in_library(db, title_query):
    """
    Search Calibre library for books matching the given title.
    Returns list of (book_id, title, formats) tuples.
    """
    results = []
    all_ids = db.all_book_ids()

    query_lower = title_query.lower()
    for book_id in all_ids:
        title = db.field_for('title', book_id)
        if query_lower in title.lower():
            formats = db.formats(book_id)
            results.append((book_id, title, formats))

    return results


def get_epub_path(db, book_id):
    """Get the filesystem path to a book's EPUB file."""
    formats = db.formats(book_id)
    if formats and 'EPUB' in formats:
        return db.format_abspath(book_id, 'EPUB')
    return None


def inject_annotations(db, book_id, annotations):
    """Write annotations to Calibre library via set_annotations_for_book."""
    if not annotations:
        print('  No annotations to inject.', file=sys.stderr)
        return

    # set_annotations_for_book expects a list of (annot_dict, timestamp_in_secs) tuples
    annots_list = []
    for a in annotations:
        # Parse the ISO timestamp back to epoch seconds
        ts_str = a.get('timestamp', '')
        try:
            dt = datetime.fromisoformat(ts_str)
            ts_secs = dt.timestamp()
        except (ValueError, TypeError):
            ts_secs = datetime.now(timezone.utc).timestamp()
        annots_list.append((a, ts_secs))

    db.set_annotations_for_book(book_id, 'EPUB', annots_list,
                                user_type='local', user='viewer')
    print(f'  Injected {len(annotations)} annotation(s) for book ID {book_id}.')


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def process_single_mrexpt(mrexpt_path, db, title_override=None):
    """Process a single .mrexpt file and import into Calibre."""
    print(f'\nProcessing: {mrexpt_path}')

    highlights = parse_mrexpt(mrexpt_path)
    if not highlights:
        print('  No highlights found in file.', file=sys.stderr)
        return False

    print(f'  Found {len(highlights)} highlight(s)')

    # Determine book title
    title_query = title_override or get_book_title_from_mrexpt(mrexpt_path)
    if not title_query:
        print('  Could not determine book title.', file=sys.stderr)
        return False

    print(f'  Book title: "{title_query}"')

    # Find in Calibre library
    matches = find_book_in_library(db, title_query)

    if not matches:
        # Try with just the first part of the title (before subtitle separators)
        short_title = re.split(r'[:\-–—]', title_query)[0].strip()
        if short_title != title_query:
            print(f'  No match for full title, trying: "{short_title}"')
            matches = find_book_in_library(db, short_title)

    if not matches:
        print(f'  Book not found in Calibre library: "{title_query}"', file=sys.stderr)
        return False

    if len(matches) > 1:
        print(f'  Multiple matches found:', file=sys.stderr)
        for book_id, title, formats in matches:
            print(f'    [{book_id}] {title} ({", ".join(formats or [])})', file=sys.stderr)
        print(f'  Using first match. Use --title for specific selection.', file=sys.stderr)

    book_id, book_title, formats = matches[0]
    print(f'  Matched to: [{book_id}] {book_title}')

    # Check for EPUB format
    epub_path = get_epub_path(db, book_id)
    if not epub_path:
        print(f'  No EPUB format available for this book.', file=sys.stderr)
        return False

    print(f'  EPUB path: {epub_path}')

    # Match highlights to EPUB positions
    matched, toc_map = match_highlights_to_epub(highlights, epub_path)
    print(f'  Matched {len(matched)}/{len(highlights)} highlights to EPUB positions')

    if not matched:
        print('  No highlights could be matched.', file=sys.stderr)
        return False

    # Build annotations
    annotations = [build_annotation(m, toc_map) for m in matched]

    # Inject into Calibre
    inject_annotations(db, book_id, annotations)
    return True


def process_mrstd(mrstd_path, db, dry_run=False):
    """Process a .mrstd backup file and import all highlights into Calibre."""
    print(f'\nParsing .mrstd backup: {mrstd_path}')

    highlights_by_book = parse_mrstd(mrstd_path)
    if not highlights_by_book:
        print('  No highlights found in backup.', file=sys.stderr)
        return

    total_highlights = sum(len(hs) for hs in highlights_by_book.values())
    print(f'  Found {total_highlights} highlight(s) across {len(highlights_by_book)} book(s)')

    success_count = 0
    fail_count = 0
    not_found_books = []

    for book_title, highlights in sorted(highlights_by_book.items()):
        print(f'\n--- {book_title} ({len(highlights)} highlights) ---')

        if dry_run:
            # Show colour distribution
            colours = {}
            for h in highlights:
                style = moonreader_color_to_calibre(h.color_int)
                c = style.get('which') or style.get('friendly_name', 'unknown')
                colours[c] = colours.get(c, 0) + 1
            print(f'  [DRY RUN] Colours: {colours}')
            if highlights:
                print(f'  First: "{highlights[0].text[:60]}..."')
                print(f'  Last:  "{highlights[-1].text[:60]}..."')
            success_count += 1
            continue

        # Find in Calibre library
        matches = find_book_in_library(db, book_title)

        if not matches:
            # Try with just the first part of the title (before subtitle separators)
            short_title = re.split(r'[:\-\–\—]', book_title)[0].strip()
            if short_title != book_title:
                print(f'  No match for full title, trying: "{short_title}"')
                matches = find_book_in_library(db, short_title)

        if not matches:
            not_found_books.append(book_title)
            print(f'  Book not found in Calibre library — skipping.', file=sys.stderr)
            fail_count += 1
            continue

        if len(matches) > 1:
            print(f'  Multiple matches, using first:', file=sys.stderr)
            for book_id, title, formats in matches:
                print(f'    [{book_id}] {title} ({", ".join(formats or [])})', file=sys.stderr)

        book_id, matched_title, formats = matches[0]
        print(f'  Matched to: [{book_id}] {matched_title}')

        epub_path = get_epub_path(db, book_id)
        if not epub_path:
            print(f'  No EPUB format available — skipping.', file=sys.stderr)
            fail_count += 1
            continue

        try:
            matched, toc_map = match_highlights_to_epub(highlights, epub_path)
            print(f'  Matched {len(matched)}/{len(highlights)} highlights to EPUB positions')

            if not matched:
                print('  No highlights could be matched — skipping.', file=sys.stderr)
                fail_count += 1
                continue

            annotations = [build_annotation(m, toc_map) for m in matched]
            inject_annotations(db, book_id, annotations)
            success_count += 1
        except Exception as e:
            print(f'  Error: {e}', file=sys.stderr)
            import traceback
            traceback.print_exc()
            fail_count += 1

    if not_found_books:
        print(f'\nBooks not found in library ({len(not_found_books)}):',
              file=sys.stderr)
        for title in not_found_books:
            print(f'  - {title}', file=sys.stderr)

    print(f'\nDone. {success_count} succeeded, {fail_count} failed '
          f'(out of {len(highlights_by_book)} books).')


def main():
    parser = argparse.ArgumentParser(
        description='Import Moon+ Reader highlights into Calibre as inline annotations.'
    )
    parser.add_argument('--mrexpt', type=str,
                        help='Path to a single .mrexpt file')
    parser.add_argument('--mrexpt-dir', type=str,
                        help='Path to directory containing .mrexpt files (sync all)')
    parser.add_argument('--mrstd', type=str,
                        help='Path to a .mrstd full backup file (imports all books)')
    parser.add_argument('--library', type=str, required=True,
                        help='Path to Calibre library directory')
    parser.add_argument('--title', type=str,
                        help='Override book title for matching (single file mode)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Parse and match but do not write to Calibre')
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='Verbose output: show per-highlight match details')

    args = parser.parse_args()

    global VERBOSE
    VERBOSE = args.verbose

    sources = sum(1 for x in [args.mrexpt, args.mrexpt_dir, args.mrstd] if x)
    if sources == 0:
        parser.error('One of --mrexpt, --mrexpt-dir, or --mrstd is required')
    if sources > 1:
        parser.error('Use only one of --mrexpt, --mrexpt-dir, or --mrstd')

    # Open Calibre library
    library_path = os.path.expanduser(args.library)
    if not os.path.isdir(library_path):
        print(f'Error: library path not found: {library_path}', file=sys.stderr)
        sys.exit(1)

    print(f'Opening Calibre library: {library_path}')
    db = libdb(library_path).new_api

    # Process based on input mode
    if args.mrstd:
        process_mrstd(args.mrstd, db, dry_run=args.dry_run)
        return

    # Collect .mrexpt files
    if args.mrexpt:
        mrexpt_files = [args.mrexpt]
    else:
        mrexpt_files = sorted(glob.glob(os.path.join(args.mrexpt_dir, '*.mrexpt')))
        if not mrexpt_files:
            print(f'No .mrexpt files found in {args.mrexpt_dir}', file=sys.stderr)
            sys.exit(1)
        print(f'Found {len(mrexpt_files)} .mrexpt file(s)')

    # Process each file
    success_count = 0
    fail_count = 0

    for mrexpt_path in mrexpt_files:
        title = args.title if len(mrexpt_files) == 1 else None
        try:
            if args.dry_run:
                highlights = parse_mrexpt(mrexpt_path)
                title_query = title or get_book_title_from_mrexpt(mrexpt_path)
                print(f'\n[DRY RUN] {mrexpt_path}')
                print(f'  Title: {title_query}')
                print(f'  Highlights: {len(highlights)}')
                if highlights:
                    print(f'  First: "{highlights[0].text[:60]}..."')
                    print(f'  Last:  "{highlights[-1].text[:60]}..."')
                    # Show colour distribution
                    colours = {}
                    for h in highlights:
                        c = moonreader_color_to_calibre(h.color_int)['which']
                        colours[c] = colours.get(c, 0) + 1
                    print(f'  Colours: {colours}')
                success_count += 1
            else:
                ok = process_single_mrexpt(mrexpt_path, db, title_override=title)
                if ok:
                    success_count += 1
                else:
                    fail_count += 1
        except Exception as e:
            print(f'  Error processing {mrexpt_path}: {e}', file=sys.stderr)
            import traceback
            traceback.print_exc()
            fail_count += 1

    print(f'\nDone. {success_count} succeeded, {fail_count} failed.')


if __name__ == '__main__':
    main()
