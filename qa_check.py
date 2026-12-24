"""
Quality check of auto-translated PO and TS files, using Mistral as a judge.

For each auto-translated entry (fuzzy in PO, unfinished in TS), deterministic
checks run first (placeholder mismatch, untranslated text), then Mistral
reviews the translation against its source and the extracted context.

USAGE:
1. Configure config.ini with the Mistral settings (mistral_key, mistral_model)
2. Run: python qa_check.py --lang fr
   Add --all to check every language file in the directory
   Add --all-entries to also check validated (non-fuzzy) entries
   Add --limit N to check only the first N entries per file

Exit code: 0 when no issue is found, 1 when at least one issue is found.
"""

import argparse
import time
from pathlib import Path

import polib
from bs4 import BeautifulSoup

import translation_common

# ======================
# CONFIGURATION
# ======================
parser = argparse.ArgumentParser(description='Check auto-translated PO/TS files with Mistral as a judge')
parser.add_argument('--all', action='store_true', help='Check all language files in the directory.')
parser.add_argument('--lang', default=None, help='Language code of the files to check (e.g., fr).')
parser.add_argument('--dir', default='translated', help='Directory containing the translated files (default: translated).')
parser.add_argument('--config', default='config.ini', help='Path to configuration file (default: config.ini)')
parser.add_argument('--all-entries', action='store_true', help='Also check validated (non-fuzzy) entries.')
parser.add_argument('--limit', type=int, default=0, help='Maximum number of entries checked per file (0 = no limit).')
parser.add_argument('--sleep', type=float, default=0.2, help='Delay between judge calls (seconds)')
args = parser.parse_args()

CHECK_ALL = args.all
LANG = args.lang
CHECK_DIR = Path(args.dir)
CONFIG_PATH = args.config
ALL_ENTRIES = args.all_entries
LIMIT = args.limit
SLEEP_TIME = args.sleep

# Load configuration into the shared provider module
translation_common.configure(translation_common.load_config(CONFIG_PATH))

# ======================
# CHECKING
# ======================
def evaluate(source: str, translation: str, context, target_lang: str, file_name: str, msgid: str):
    """Check one entry. Returns a result dict, or None when everything is fine."""
    if translation_common.find_placeholders(source) != translation_common.find_placeholders(translation):
        return {'file': file_name, 'msgid': msgid, 'status': 'issue',
                'issues': ['Placeholders differ between source and translation']}

    if translation.strip() == source.strip() and any(c.isalpha() for c in source):
        return {'file': file_name, 'msgid': msgid, 'status': 'warning',
                'issues': ['Translation is identical to the source']}

    verdict = translation_common.judge_translation(source, translation, target_lang, context=context)
    time.sleep(SLEEP_TIME)

    if verdict['status'] == 'error':
        return {'file': file_name, 'msgid': msgid, 'status': 'warning',
                'issues': verdict['issues']}
    if verdict['status'] == 'issue':
        return {'file': file_name, 'msgid': msgid, 'status': 'issue',
                'issues': verdict['issues']}
    return None

def check_po_file(path: Path, target_lang: str):
    """Check the auto-translated entries of a PO file. Returns (results, checked_count)."""
    results = []
    checked = 0
    po = polib.pofile(str(path))

    for entry in po:
        if not entry.msgid:
            continue

        source = entry.msgid
        if entry.msgid_plural:
            source = f"{entry.msgid} / {entry.msgid_plural}"
            translation = ' / '.join(entry.msgstr_plural.values())
        else:
            translation = entry.msgstr

        if not translation.strip():
            continue  # untranslated
        if not ALL_ENTRIES and 'fuzzy' not in entry.flags:
            continue  # validated by a human
        if LIMIT and checked >= LIMIT:
            break

        result = evaluate(source, translation, translation_common.po_entry_context(entry),
                          target_lang, path.name, entry.msgid)
        if result:
            results.append(result)
        checked += 1

    return results, checked

def check_ts_file(path: Path, target_lang: str):
    """Check the auto-translated entries of a TS file. Returns (results, checked_count)."""
    results = []
    checked = 0

    with open(path, 'r', encoding='utf-8') as f:
        soup = BeautifulSoup(f, 'xml')

    for message in soup.find_all('message'):
        source_tag = message.find('source')
        translation_tag = message.find('translation')
        if not source_tag or not translation_tag:
            continue
        # Embedded tags are skipped, as in translate.py
        if source_tag.find() is not None or translation_tag.find() is not None:
            continue

        source = source_tag.string or ''
        translation = translation_tag.string or ''
        if not source.strip() or not translation.strip():
            continue  # untranslated
        if message.get('type') != 'unfinished' and not ALL_ENTRIES:
            continue  # validated by a human
        if LIMIT and checked >= LIMIT:
            break

        result = evaluate(source, translation, translation_common.ts_message_context(message),
                          target_lang, path.name, source)
        if result:
            results.append(result)
        checked += 1

    return results, checked

# ======================
# MAIN
# ======================
def main() -> None:
    if CHECK_ALL and LANG:
        print("Error: --all and --lang cannot be used simultaneously. Use either --all or --lang.")
        exit(2)

    if CHECK_ALL:
        files = sorted(CHECK_DIR.glob('*.po')) + sorted(CHECK_DIR.glob('*.ts'))
    elif LANG:
        files = [CHECK_DIR / f'{LANG}{ext}' for ext in ('.po', '.ts')]
        files = [f for f in files if f.exists()]
    else:
        print("Please specify a language with --lang or use --all to check all files.")
        exit(2)

    if not files:
        print(f"No .po or .ts file found in {CHECK_DIR}")
        exit(2)

    if not translation_common.CONFIG['mistral_key']:
        print("\u2717 Mistral API key is required in config.ini (mistral_key)")
        exit(2)

    if not translation_common.init_mistral(files[0].stem.split('_')[0]):
        exit(2)

    all_results = []
    total_checked = 0
    for file in files:
        target_lang = file.stem.split('_')[0]
        if file.suffix == '.po':
            results, checked = check_po_file(file, target_lang)
        else:
            results, checked = check_ts_file(file, target_lang)
        all_results.extend(results)
        total_checked += checked
        print(f"{file.name}: {checked} entries checked, {len(results)} flagged")

    print()
    for result in all_results:
        print(f"{result['status'].upper()} {result['file']}: {result['msgid']}")
        for issue in result['issues']:
            print(f"  - {issue}")

    issues = [r for r in all_results if r['status'] == 'issue']
    warnings = [r for r in all_results if r['status'] == 'warning']
    print(f"\nChecked {total_checked} entries: {len(issues)} with issues, {len(warnings)} warnings.")
    exit(1 if issues else 0)

if __name__ == "__main__":
    main()
