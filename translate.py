"""
Universal translation script for PO and TS files with DeepL, Argostranslate, LINDAT, Apertium, and Mistral support
- Translates entries with EMPTY target strings OR non-validated translations (fuzzy/unfinished)
- Automatically adds standard PO headers to ensure compatibility with Poedit
- Configuration via config.ini file
- Provider logic (initialization and translation) is shared in translation_common.py

USAGE:
1. pip install -r requirements.txt
2. For Argostranslate: run once `argospm install translate-en_<LANG>` https://www.argosopentech.com/argospm/index/
3. Configure config.ini with your provider (argostranslate, deepl, lindat, apertium, or mistral) and the matching API key if needed
4. Run: python translate.py --lang fr
   Add --retranslate to force re-translation of ALL entries
   Add --skip-fuzzy to skip entries already marked as fuzzy
"""

import argparse
import re
import time
from pathlib import Path
from typing import Optional

import polib
from bs4 import BeautifulSoup
from tqdm import tqdm

import translation_common

# ======================
# CONFIGURATION
# ======================
parser = argparse.ArgumentParser(description='Translate PO/TS files using configured provider')
parser.add_argument('--all', action='store_true', help='Process all available languages in the directory.')
parser.add_argument('--lang', default=None, help='Target language code (e.g., fr, es, fa). If not provided, all available languages in the directory will be processed.')
parser.add_argument('--sleep', type=float, default=0.2, help='Delay between translations (seconds)')
parser.add_argument('--config', default='config.ini', help='Path to configuration file (default: config.ini)')
parser.add_argument('--retranslate', action='store_true', help='Re-translate ALL entries (including validated ones)')
parser.add_argument('--skip-fuzzy', action='store_true', help='Skip entries already marked as fuzzy')
args = parser.parse_args()

TARGET_LANG = args.lang
SLEEP_TIME = args.sleep
CONFIG_PATH = args.config
RETRANSLATE_ALL = args.retranslate
SKIP_FUZZY = args.skip_fuzzy
BASE_DIR = Path.cwd()

# Load configuration into the shared provider module
translation_common.configure(translation_common.load_config(CONFIG_PATH))

def list_available_languages(directory: Path, extensions: list = [".po", ".ts"]) -> list:
    """List all available language codes from files in the directory."""
    languages = set()
    for file in directory.glob("*"):
        if file.suffix.lower() in extensions:
            # Extraire le code de langue du nom de fichier (ex: fr.po → fr)
            lang_code = file.stem.split("_")[0]  # Gère les cas comme fr.po ou fr_FR.po
            if len(lang_code) == 2:  # Vérifie que c'est un code de langue valide (ex: fr, es)
                languages.add(lang_code)
    return sorted(languages)

# ======================
# TRANSLATION
# ======================
# Placeholders must reach the translated file unchanged.
# Sent as-is to the engine, their content gets translated too ("{name}" -> "{namn}").
# They are swapped for opaque sentinels before translation and restored afterwards.
# Covers QualCoder "{name}"/"{0}", Qt "%1"/"%2" and printf "%s", "%(name)s", "%.2f".
PLACEHOLDER_RE = re.compile(
    r'\{[^{}]*\}'
    r'|%\([^)]+\)\w'
    r'|%-?\d*(\.\d+)?\w'
)
SENTINEL_START = '\ue000'
SENTINEL_END = '\ue001'

def protect_placeholders(text: str):
    """Replace {placeholders} with sentinels. Returns (protected_text, placeholders)."""
    placeholders = []

    def _replace(match):
        placeholders.append(match.group(0))
        return f'{SENTINEL_START}{len(placeholders) - 1}{SENTINEL_END}'

    return PLACEHOLDER_RE.sub(_replace, text), placeholders

def restore_placeholders(text: str, placeholders: list) -> Optional[str]:
    """Put placeholders back. Returns None if the engine dropped or altered a sentinel."""
    for index, placeholder in enumerate(placeholders):
        sentinel = f'{SENTINEL_START}{index}{SENTINEL_END}'
        if sentinel not in text:
            return None
        text = text.replace(sentinel, placeholder)
    return text

def translate_text(text: str, context: Optional[str] = None) -> str:
    """Translate text using the configured provider, leaving {placeholders} untouched.
    If a placeholder cannot be restored, the source text is returned unchanged.
    The optional context is only used by LLM providers (e.g. Mistral)."""
    if not text or not text.strip():
        return text

    protected, placeholders = protect_placeholders(text)
    translated = translation_common.translate(protected, TARGET_LANG, context=context)
    restored = restore_placeholders(translated, placeholders)
    return restored if restored is not None else text

def po_entry_context(entry) -> str:
    """Build translation context from PO translator/extracted comments and code references"""
    parts = []
    if entry.tcomment:
        parts.append(f"Translator comment: {entry.tcomment}")
    if entry.comment:
        parts.append(f"Code comment: {entry.comment}")
    if entry.occurrences:
        refs = ', '.join(f'{file}:{line}' if line else file for file, line in entry.occurrences)
        parts.append(f"Code references: {refs}")
    return '; '.join(parts)

def ts_message_context(message) -> Optional[str]:
    """Build translation context from the TS context name (UI section)"""
    context = message.find_parent('context')
    if context:
        name = context.find('name')
        if name and name.text:
            return f"UI section: {name.text}"
    return None

def entry_has_translation(entry) -> bool:
    """Check whether an entry already has a translation (plural-aware)"""
    if entry.msgid_plural:
        return any(value.strip() for value in entry.msgstr_plural.values())
    return bool(entry.msgstr and entry.msgstr.strip())

def should_translate_entry(entry) -> bool:
    """Check if an entry should be (re)translated"""
    if RETRANSLATE_ALL:
        return bool(entry.msgid and entry.msgid.strip())

    # Skip if entry is marked as fuzzy and we want to skip fuzzy entries
    if SKIP_FUZZY and "fuzzy" in entry.flags:
        return False

    # Translate if empty
    if not entry_has_translation(entry):
        return bool(entry.msgid and entry.msgid.strip())

    # Re-translate if fuzzy (non-validated)
    if "fuzzy" in entry.flags:
        return bool(entry.msgid and entry.msgid.strip())

    return False

# ======================
# PO FILE PROCESSING
# ======================
def process_po_file() -> int:
    """Clean, deduplicate, and translate empty or non-validated strings in PO file"""
    if not PO_INPUT.exists():
        return 0

    # Already translated -> skip this file (unless re-translation was requested)
    if PO_OUTPUT.exists() and not RETRANSLATE_ALL:
        print(f"  \u21B7 {PO_OUTPUT.name} already exists in translated/, skipping")
        return 0

    po = polib.pofile(str(PO_INPUT))
    translated_count = 0
    duplicates_merged = 0

    # Separate header entry from regular entries
    regular_entries = []

    for entry in po:
        if entry.msgid == "":
            # Skip header entry - we'll recreate it properly
            continue
        regular_entries.append(entry)

    # Process regular entries for deduplication
    seen = {}
    for entry in regular_entries:
        # For msgid, we need to preserve the exact string including newlines
        # but strip leading/trailing whitespace for deduplication key
        original_msgid = entry.msgid

        # Create a normalized key for deduplication (strip whitespace)
        if original_msgid:
            norm_key = original_msgid.strip()
        else:
            norm_key = original_msgid

        # Keep the original msgid as-is (preserve formatting)
        cleaned_msgid = original_msgid

        # For msgstr, preserve the original as-is
        cleaned_msgstr = entry.msgstr

        # Handle duplicates - use the first occurrence and merge translations
        if norm_key in seen:
            existing = seen[norm_key]
            # If existing has no translation but current does, use current
            if not entry_has_translation(existing) and entry_has_translation(entry):
                existing.msgstr = entry.msgstr
                existing.msgstr_plural = entry.msgstr_plural.copy()
                existing.flags = entry.flags.copy()
                existing.occurrences = entry.occurrences.copy()
            duplicates_merged += 1
        else:
            # Create a new entry with original values (preserving formatting,
            # including plural forms)
            new_entry = polib.POEntry(
                msgid=cleaned_msgid,
                msgstr=cleaned_msgstr,
                msgid_plural=entry.msgid_plural,
                msgstr_plural=entry.msgstr_plural.copy(),
                comment=entry.comment,
                tcomment=entry.tcomment,
                occurrences=entry.occurrences.copy(),
                flags=entry.flags.copy(),
            )
            seen[norm_key] = new_entry

    # Second pass: translate empty or non-validated strings
    entries_to_process = list(seen.values())
    for entry in tqdm(entries_to_process, desc=f"Processing {PO_INPUT.name}"):
        if entry.msgid and should_translate_entry(entry):
            # For translation, use the stripped msgid
            text = entry.msgid.strip() if entry.msgid else ""
            if text:
                context = po_entry_context(entry)
                new_translation = translate_text(text, context=context)
                time.sleep(SLEEP_TIME)
                if new_translation and new_translation != text:
                    if entry.msgid_plural:
                        plural_text = entry.msgid_plural.strip()
                        new_plural = translate_text(plural_text, context=context) if plural_text else new_translation
                        time.sleep(SLEEP_TIME)
                        indices = sorted((str(k) for k in entry.msgstr_plural.keys()), key=int) or ['0', '1']
                        entry.msgstr_plural = {
                            key: new_translation if key == '0' else new_plural
                            for key in indices
                        }
                    else:
                        entry.msgstr = new_translation
                    # Ensure fuzzy flag is set (but don't duplicate it)
                    if "fuzzy" not in entry.flags:
                        entry.flags.append("fuzzy")
                    translated_count += 1

    # Create a new PO file with processed entries
    new_po = polib.POFile()

    # Keep the source file-level comments (translator credits, ...); when there
    # are none, use a short comment instead of polib's empty "#" header line
    new_po.header = po.header or 'Auto-generated by translate.py'

    # Header: keep the source fields (Plural-Forms, Content-Transfer-Encoding,
    # original POT-Creation-Date, ...) and only refresh what describes this
    # generated file. Defaults guarantee the essentials when the source has none.
    provider = translation_common.CONFIG['provider']
    provider_name = {"deepl": "DeepL", "lindat": "LINDAT", "apertium": "Apertium",
                     "mistral": "Mistral"}.get(provider, "Argostranslate")
    metadata = {
        "Project-Id-Version": "PACKAGE VERSION",
        "POT-Creation-Date": time.strftime("%Y-%m-%d %H:%M%z"),
        "MIME-Version": "1.0",
        "Content-Type": "text/plain; charset=UTF-8",
    }
    metadata.update(po.metadata)
    metadata.update({
        "PO-Revision-Date": time.strftime("%Y-%m-%d %H:%M%z"),
        "Last-Translator": f"Auto-translated via {provider_name} (EN -> {TARGET_LANG.upper()})",
        "Language-Team": f"{TARGET_LANG.upper()} <LL@li.org>",
        "Language": TARGET_LANG,
        "X-Generator": f"{provider_name} + Custom Script",
    })
    new_po.metadata = metadata

    # Add all processed entries
    for entry in entries_to_process:
        new_po.append(entry)

    new_po.save(str(PO_OUTPUT))

    if duplicates_merged:
        print(f"  \u2713 Merged {duplicates_merged} duplicates")
    print(f"  \u2713 Translated {translated_count} strings (marked as fuzzy) -> {PO_OUTPUT.name}")
    return translated_count

# ======================
# TS FILE PROCESSING
# ======================
def process_ts_file() -> int:
    """Translate empty or non-validated <translation> tags in TS file"""
    if not TS_INPUT.exists():
        return 0

    # Already translated -> skip this file (unless re-translation was requested)
    if TS_OUTPUT.exists() and not RETRANSLATE_ALL:
        print(f"  \u21B7 {TS_OUTPUT.name} already exists in translated/, skipping")
        return 0

    with open(TS_INPUT, 'r', encoding='utf-8') as f:
        soup = BeautifulSoup(f, 'xml')

    messages = soup.find_all('message')
    translated_count = 0
    skipped_tagged = 0

    for message in tqdm(messages, desc=f"Processing {TS_INPUT.name}"):
        source = message.find('source')
        translation = message.find('translation')

        if source and translation:
            # Reassigning .string would destroy embedded tags (<x>, <numerusform>, ...)
            if source.find() is not None or translation.find() is not None:
                skipped_tagged += 1
                continue

            source_text = source.string
            translation_text = translation.string if translation.string else ""

            # Check if we should (re)translate this entry
            should_translate = False

            if RETRANSLATE_ALL:
                should_translate = bool(source_text and source_text.strip())
            elif SKIP_FUZZY and message.get('type') == 'unfinished':
                # Skip if we want to skip unfinished entries
                should_translate = False
            else:
                # Translate if empty
                if not translation_text or not translation_text.strip():
                    should_translate = bool(source_text and source_text.strip())
                # Re-translate if unfinished (non-validated)
                elif message.get('type') == 'unfinished':
                    should_translate = bool(source_text and source_text.strip())

            if should_translate:
                text = source_text.strip()
                if text:
                    new_translation = translate_text(text, context=ts_message_context(message))
                    if new_translation and new_translation != text:
                        translation.string = new_translation
                        message['type'] = 'unfinished'  # <-- MARQUE COMME UNFINISHED
                        translated_count += 1
                    time.sleep(SLEEP_TIME)

    with open(TS_OUTPUT, 'w', encoding='utf-8') as f:
        f.write(str(soup))

    print(f"  \u2713 Translated {translated_count} strings (marked as unfinished) -> {TS_OUTPUT.name}")
    if skipped_tagged:
        print(f"  \u26A0 Skipped {skipped_tagged} entries with embedded tags (manual translation required)")
    return translated_count

# ======================
# MAIN
# ======================
def main() -> None:
    # Check for conflicts between --all and --lang
    if args.all and args.lang:
        print("Error: --all and --lang cannot be used simultaneously. Use either --all or --lang.")
        return

    # If --all is used, ignore --lang and process all languages
    if args.all:
        available_languages = list_available_languages(BASE_DIR)
        if not available_languages:
            print("No language files (.po or .ts) found in the directory.")
            return
        print(f"Detected languages: {', '.join(available_languages)}")
    elif args.lang:
        available_languages = [args.lang]
    else:
        print("Please specify a language with --lang or use --all to process all languages.")
        return

    global TARGET_LANG, PO_INPUT, PO_OUTPUT, TS_INPUT, TS_OUTPUT

    for lang in available_languages:
        TARGET_LANG = lang

        # Reload configuration for each language
        translation_common.configure(translation_common.load_config(CONFIG_PATH))

        # Recalculate file paths for the current language
        TRANSLATED_DIR = BASE_DIR / "translated"
        TRANSLATED_DIR.mkdir(exist_ok=True)
        PO_INPUT = BASE_DIR / f"{TARGET_LANG}.po"
        PO_OUTPUT = TRANSLATED_DIR / f"{TARGET_LANG}.po"
        TS_INPUT = BASE_DIR / f"{TARGET_LANG}.ts"
        TS_OUTPUT = TRANSLATED_DIR / f"{TARGET_LANG}.ts"

        # Check if files exist
        if not PO_INPUT.exists() and not TS_INPUT.exists():
            print(f"No .po or .ts file found for language {TARGET_LANG}")
            continue

        # If every existing input file already has its output in translated/, skip the language
        # (unless re-translation was requested)
        po_done = (not PO_INPUT.exists()) or (PO_OUTPUT.exists() and not RETRANSLATE_ALL)
        ts_done = (not TS_INPUT.exists()) or (TS_OUTPUT.exists() and not RETRANSLATE_ALL)
        if po_done and ts_done:
            print(f"\u21B7 {TARGET_LANG}: already in translated/, skipping")
            continue

        # Initialize the translation provider
        # If the language is not supported (e.g., not in Argos), skip and go to the next one;
        # any other provider failure is fatal
        if not translation_common.init_provider(TARGET_LANG):
            if translation_common.CONFIG['provider'] == 'argostranslate':
                continue
            exit(1)

        # Process files
        mode_description = "ALL entries" if RETRANSLATE_ALL else "empty and non-validated entries"
        provider = translation_common.CONFIG['provider']
        print(f"\nTranslating {mode_description} to {TARGET_LANG.upper()} with {provider.upper()}")
        print("-" * 50)

        total = process_po_file() + process_ts_file()
        print(f"\n\u2713 Done! {total} strings translated and marked for review for {TARGET_LANG.upper()}.")

if __name__ == "__main__":
    main()
