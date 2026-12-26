"""
Shared translation provider logic for translate.py and translate_md.py.

Supports DeepL, Argostranslate, LINDAT, Apertium, and Mistral, configured via config.ini.
Both scripts call configure() at startup (and translate.py again for each
language) and then rely on init_provider() and translate().

Successful translations are cached in memory and in a JSON file (cache_file in
config.ini, translation_cache.json by default) so repeated strings trigger a
single provider call, even across runs. Failed calls are retried with exponential
backoff before giving up and returning the source text.
"""

import atexit
import configparser
import hashlib
import json
import logging
import os
import re
import time
from typing import Optional

# Suppress Argostranslate warnings
logging.getLogger("argostranslate").setLevel(logging.ERROR)

# ======================
# CONFIGURATION
# ======================
CONFIG = {
    'provider': 'argostranslate',
    'deepl_key': '',
    'deepl_endpoint': 'https://api-free.deepl.com/v2/translate',
    'lindat_endpoint': 'https://lindat.mff.cuni.cz/services/translation/api/v2',
    'apertium_endpoint': 'https://apertium.org/apy/translate',
    'cache_file': 'translation_cache.json',
    'mistral_key': '',
    'mistral_model': 'mistral-small-latest',
    'mistral_endpoint': 'https://api.mistral.ai/v1/chat/completions',
    'mistral_system_prompt_file': '',
    'mistral_glossary_file': '',
    'mistral_examples_file': '',
    # Loaded from the files above by configure()
    'mistral_extra': '',
    'mistral_glossary': '',
    'mistral_examples': '',
}

def load_config(config_path: str) -> dict:
    """Read config.ini and return provider settings"""
    config = configparser.ConfigParser()
    config.read(config_path)
    return {
        'provider': config.get('translation', 'provider', fallback='argostranslate').strip().lower(),
        'deepl_key': config.get('translation', 'deepl_key', fallback='').strip(),
        'deepl_endpoint': config.get('translation', 'deepl_endpoint', fallback=CONFIG['deepl_endpoint']).strip(),
        'lindat_endpoint': config.get('translation', 'lindat_endpoint', fallback=CONFIG['lindat_endpoint']).strip(),
        'apertium_endpoint': config.get('translation', 'apertium_endpoint', fallback=CONFIG['apertium_endpoint']).strip(),
        'cache_file': config.get('translation', 'cache_file', fallback=CONFIG['cache_file']).strip(),
        'mistral_key': config.get('translation', 'mistral_key', fallback='').strip(),
        'mistral_model': config.get('translation', 'mistral_model', fallback='mistral-small-latest').strip(),
        'mistral_endpoint': config.get('translation', 'mistral_endpoint', fallback=CONFIG['mistral_endpoint']).strip(),
        'mistral_system_prompt_file': config.get('translation', 'mistral_system_prompt_file', fallback='').strip(),
        'mistral_glossary_file': config.get('translation', 'mistral_glossary_file', fallback='').strip(),
        'mistral_examples_file': config.get('translation', 'mistral_examples_file', fallback='').strip(),
    }

def configure(values: dict) -> None:
    """Update provider settings, e.g. after reloading config.ini for each language"""
    CONFIG.update(values)
    _load_mistral_prompt_files()
    _setup_cache()

def _load_mistral_prompt_files() -> None:
    """Load optional Mistral prompt files (extra instructions, glossary, examples)"""
    for key, file_key in (('mistral_extra', 'mistral_system_prompt_file'),
                          ('mistral_glossary', 'mistral_glossary_file'),
                          ('mistral_examples', 'mistral_examples_file')):
        path = CONFIG.get(file_key, '')
        CONFIG[key] = ''
        if not path:
            continue
        try:
            with open(path, 'r', encoding='utf-8') as f:
                CONFIG[key] = f.read().strip()
        except OSError:
            print(f"\u26A0 Mistral prompt file not found, ignored: {path}")

# ======================
# LANGUAGE CODE MAPPING
# ======================
# Apertium uses 3-letter language codes, we need to map 2-letter codes
LANG_CODE_MAP = {
    'en': 'eng', 'es': 'spa', 'fr': 'fra', 'de': 'deu', 'it': 'ita', 'pt': 'por',
    'ca': 'cat', 'ru': 'rus', 'nl': 'nld', 'sv': 'swe', 'da': 'dan', 'no': 'nob',
    'pl': 'pol', 'uk': 'ukr', 'ro': 'ron', 'bg': 'bul', 'hr': 'hrv', 'sl': 'slv',
    'cs': 'ces', 'sk': 'slk', 'hu': 'hun', 'fi': 'fin', 'et': 'est', 'lv': 'lav',
    'lt': 'lit', 'el': 'ell', 'tr': 'tur', 'ar': 'ara', 'he': 'heb', 'hi': 'hin',
    'bn': 'ben', 'ja': 'jpn', 'ko': 'kor', 'zh': 'zho', 'th': 'tha', 'vi': 'vie'
}

def get_apertium_lang_code(lang_2letter: str) -> str:
    """Convert 2-letter language code to 3-letter Apertium code"""
    return LANG_CODE_MAP.get(lang_2letter.lower(), lang_2letter)

# ======================
# PLACEHOLDERS
# ======================
# Placeholders must reach the translated file unchanged. Covers QualCoder
# "{name}"/"{0}", Qt "%1"/"%2" and printf "%s", "%(name)s", "%.2f".
PLACEHOLDER_RE = re.compile(
    r'\{[^{}]*\}'
    r'|%\([^)]+\)\w'
    r'|%-?\d*(\.\d+)?\w'
)

def find_placeholders(text: str) -> list:
    """Return the sorted list of placeholders found in text"""
    return sorted(match.group(0) for match in PLACEHOLDER_RE.finditer(text))

# ======================
# PROVIDER STATE
# ======================
argos_from_lang = None
argos_to_lang = None
deepL_translator = None
lindat_session = None
apertium_session = None
mistral_session = None

# ======================
# CACHE AND RETRY
# ======================
# Translations are cached in memory and, unless cache_file is empty, in a JSON
# file so that repeated strings trigger a single provider call even across runs.
# The cache key covers the provider, text, language, Mistral context and a
# fingerprint of the Mistral model and prompt files: editing the glossary or
# examples invalidates old entries instead of serving stale translations.
# last_call_cached tells callers whether the last translate() call was served
# from the cache, so they can skip their delay between provider calls.
translation_cache = {}
last_call_cached = False
_cache_file = None  # path of the persistent cache, None when disabled
_cache_dirty = 0    # new entries since the last save

MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2.0
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
# Response shape or programming errors: retrying cannot succeed and only
# wastes time with backoff delays
NON_RETRYABLE_ERRORS = (AttributeError, TypeError, ValueError, KeyError, IndexError)
CACHE_SAVE_EVERY = 25  # new entries between two saves to disk

def _setup_cache() -> None:
    """Load the persistent cache designated by the cache_file setting.
    Does nothing when the setting did not change since the previous call."""
    global _cache_file
    path = CONFIG.get('cache_file', '').strip() or None
    if path == _cache_file:
        return
    _save_cache()
    _cache_file = path
    translation_cache.clear()
    if path and os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                translation_cache.update(data)
        except (OSError, ValueError):
            print(f"Warning: could not read cache file, starting empty: {path}")

def _cache_key(text: str, target_lang: str, context: Optional[str]) -> str:
    """Build the cache key. Mistral entries also depend on the context and on a
    fingerprint of the model and prompt files, other providers ignore them."""
    provider = CONFIG['provider']
    if provider == 'mistral':
        fingerprint_source = '\n'.join([CONFIG['mistral_model'],
                                        CONFIG.get('mistral_extra', ''),
                                        CONFIG.get('mistral_glossary', ''),
                                        CONFIG.get('mistral_examples', '')])
        fingerprint = hashlib.sha1(fingerprint_source.encode('utf-8')).hexdigest()
        return json.dumps([provider, text, target_lang, context or '', fingerprint])
    return json.dumps([provider, text, target_lang])

def _save_cache() -> None:
    """Write new cache entries to disk atomically. No-op when persistence is
    disabled or when there is nothing new to save."""
    global _cache_dirty
    if not _cache_file or not _cache_dirty:
        return
    tmp_path = _cache_file + '.tmp'
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(translation_cache, f, ensure_ascii=False)
        os.replace(tmp_path, _cache_file)
        _cache_dirty = 0
    except OSError as e:
        print(f"Warning: could not write cache file {_cache_file}: {e}")

def _on_cache_write() -> None:
    """Record a new entry and persist it regularly and at interpreter exit"""
    global _cache_dirty
    if not _cache_file:
        return
    _cache_dirty += 1
    if _cache_dirty >= CACHE_SAVE_EVERY:
        _save_cache()

atexit.register(_save_cache)

# ======================
# PROVIDER INITIALIZATION
# ======================
# Each init function returns True when ready and False on failure (after
# printing the reason). Callers decide whether to skip a language or exit.

def init_provider(target_lang: str) -> bool:
    """Initialize the configured provider. Returns True if ready, False on failure."""
    provider = CONFIG['provider']

    if provider == 'deepl':
        return init_deepl(target_lang)
    elif provider == 'lindat':
        return init_lindat(target_lang)
    elif provider == 'apertium':
        return init_apertium(target_lang)
    elif provider == 'mistral':
        return init_mistral(target_lang)
    else:
        return init_argos(target_lang)

def init_argos(target_lang: str) -> bool:
    """Initialize Argostranslate with EN -> target_lang.
    Returns False if the language pair does not exist or init fails."""
    global argos_from_lang, argos_to_lang
    try:
        from argostranslate import package, translate
    except ImportError:
        print("Argostranslate module is not installed (pip install argostranslate)")
        return False

    try:
        installed_languages = translate.get_installed_languages()
        from_lang = next((l for l in installed_languages if l.code == "en"), None)
        to_lang = next((l for l in installed_languages if l.code == target_lang), None)

        if not from_lang or not to_lang:
            print(f"Installing EN -> {target_lang} models...")
            package.update_package_index()
            available = package.get_available_packages()
            pkg = next((p for p in available if p.from_code == "en" and p.to_code == target_lang), None)

            # Language pair does not exist in Argos
            if pkg is None:
                print(f"\u26A0 Language pair EN -> {target_lang} does not exist in Argos")
                return False

            package.install_package_for_language_pair("en", target_lang)
            # Reload installed languages
            installed_languages = translate.get_installed_languages()
            from_lang = next(l for l in installed_languages if l.code == "en")
            to_lang = next(l for l in installed_languages if l.code == target_lang)

        argos_from_lang, argos_to_lang = from_lang, to_lang
        print(f"\u2713 Argostranslate ready (EN -> {target_lang.upper()})")
        return True
    except Exception as e:
        print(f"\u26A0 Argostranslate init failed for {target_lang}: {e}")
        return False

def init_deepl(target_lang: str) -> bool:
    """Initialize DeepL translator. Returns True if ready, False on failure."""
    global deepL_translator
    if not CONFIG['deepl_key'] or CONFIG['deepl_key'] == 'None' or CONFIG['deepl_key'] == '':
        print("\u2717 DeepL API key is required in config.ini")
        return False

    try:
        import deepl
    except ImportError:
        print("\u2717 DeepL module is not installed (pip install deepl)")
        return False

    try:
        deepL_translator = deepl.Translator(CONFIG['deepl_key'])
        print(f"\u2713 DeepL ready (EN -> {target_lang.upper()})")
        return True
    except deepl.exceptions.AuthorizationException:
        print("\u2717 DeepL API key is invalid")
        return False
    except Exception as e:
        print(f"\u2717 DeepL init failed: {e}")
        return False

def init_lindat(target_lang: str) -> bool:
    """Initialize LINDAT translation service. Returns True if ready, False on failure."""
    global lindat_session
    try:
        import requests
        lindat_session = requests.Session()

        # Test the connection by getting available models
        models_url = f"{CONFIG['lindat_endpoint']}/models/"
        response = lindat_session.get(models_url)

        if response.status_code != 200:
            print(f"\u2717 LINDAT API connection failed with status {response.status_code}")
            return False

        # Check if the model for EN -> target_lang exists
        model_name = f"en-{target_lang}"
        model_exists = model_name in response.text

        if not model_exists:
            print(f"\u26A0 Warning: Model {model_name} may not be available on LINDAT")
            print(f"   Available models: {response.text[:500]}...")

        print(f"\u2713 LINDAT ready (EN -> {target_lang.upper()})")
        return True
    except Exception as e:
        print(f"\u2717 LINDAT init failed: {e}")
        return False

def init_apertium(target_lang: str) -> bool:
    """Initialize Apertium translation service. Returns True if ready, False on failure."""
    global apertium_session
    try:
        import requests
        apertium_session = requests.Session()

        # Test the connection by listing available pairs
        list_url = "https://apertium.org/apy/listPairs"
        response = apertium_session.get(list_url, timeout=10)

        if response.status_code != 200:
            print(f"\u2717 Apertium API connection failed with status {response.status_code}")
            return False

        # Check if the pair for EN -> target_lang exists
        source_3letter = get_apertium_lang_code('en')
        target_3letter = get_apertium_lang_code(target_lang)
        pair_exists = f'"sourceLanguage": "{source_3letter}", "targetLanguage": "{target_3letter}"' in response.text

        if not pair_exists:
            print(f"\u26A0 Warning: Language pair {source_3letter}-{target_3letter} may not be available on Apertium")
            print("   You can check available pairs at: https://apertium.org/apy/listPairs")

        print(f"\u2713 Apertium ready (EN -> {target_lang.upper()})")
        return True
    except Exception as e:
        print(f"\u2717 Apertium init failed: {e}")
        return False

def init_mistral(target_lang: str) -> bool:
    """Initialize Mistral translation. Returns True if ready, False on failure."""
    global mistral_session
    if not CONFIG['mistral_key'] or CONFIG['mistral_key'] == 'None' or CONFIG['mistral_key'] == '':
        print("\u2717 Mistral API key is required in config.ini (mistral_key)")
        return False

    try:
        import requests
        mistral_session = requests.Session()
        mistral_session.headers.update({
            'Authorization': f"Bearer {CONFIG['mistral_key']}",
            'Content-Type': 'application/json',
        })

        # Test the connection by listing available models
        endpoint = CONFIG['mistral_endpoint'].rstrip('/')
        base = endpoint[:-len('/chat/completions')] if endpoint.endswith('/chat/completions') else endpoint
        response = mistral_session.get(f"{base}/models", timeout=30)
        if response.status_code != 200:
            print(f"\u2717 Mistral API connection failed with status {response.status_code}")
            return False

        print(f"\u2713 Mistral ready (EN -> {target_lang.upper()}, model {CONFIG['mistral_model']})")
        return True
    except Exception as e:
        print(f"\u2717 Mistral init failed: {e}")
        return False

# ======================
# TRANSLATION
# ======================
def _translate_once(text: str, target_lang: str, context: Optional[str] = None) -> str:
    """Single provider call. Raises on failure so translate() can retry."""
    provider = CONFIG['provider']
    if provider == 'deepl':
        result = deepL_translator.translate_text(text, target_lang=target_lang)
        return result.text
    elif provider == 'lindat':
        return translate_with_lindat(text, target_lang)
    elif provider == 'apertium':
        return translate_with_apertium(text, target_lang)
    elif provider == 'mistral':
        return translate_with_mistral(text, target_lang, context=context)
    else:
        return argos_from_lang.get_translation(argos_to_lang).translate(text)

def _is_retryable(error: Exception) -> bool:
    """Network and server errors are retried; response shape errors and
    client errors (auth, bad request) fail fast instead of being retried"""
    if isinstance(error, NON_RETRYABLE_ERRORS):
        return False
    try:
        import requests
    except ImportError:
        return True
    if isinstance(error, requests.exceptions.HTTPError):
        response = error.response
        if response is not None:
            return response.status_code in RETRYABLE_STATUS_CODES
    return True

def translate(text: str, target_lang: str, context: Optional[str] = None) -> str:
    """Translate text using the configured provider. Returns the source text on
    error after retries. Successful translations are cached in memory and on
    disk; the optional context is only used by LLM providers (e.g. Mistral)."""
    global last_call_cached
    if not text or not text.strip():
        return text

    cache_key = _cache_key(text, target_lang, context)
    if cache_key in translation_cache:
        last_call_cached = True
        return translation_cache[cache_key]
    last_call_cached = False

    for attempt in range(MAX_RETRIES):
        try:
            result = _translate_once(text, target_lang, context)
        except Exception as e:
            if attempt + 1 < MAX_RETRIES and _is_retryable(e):
                time.sleep(RETRY_BACKOFF_SECONDS * (2 ** attempt))
                continue
            print(f"Translation error: {e}")
            return text
        translation_cache[cache_key] = result
        _on_cache_write()
        return result
    return text

def translate_with_lindat(text: str, target_lang: str) -> str:
    """Translate text using LINDAT API. Raises on failure."""
    import requests

    model_name = f"en-{target_lang}"
    url = f"{CONFIG['lindat_endpoint']}/models/{model_name}"

    try:
        response = lindat_session.post(url, data={'input_text': text}, timeout=30)
        response.raise_for_status()
    except requests.exceptions.RequestException:
        # Try with source and target parameters as fallback
        url = f"{CONFIG['lindat_endpoint']}/languages/"
        response = lindat_session.post(url, data={
            'input_text': text,
            'src': 'en',
            'tgt': target_lang
        }, timeout=30)
        response.raise_for_status()
    # Strip whitespace and newlines from response
    result = response.text.strip()
    # Ensure proper UTF-8 encoding
    return result.encode('utf-8', 'ignore').decode('utf-8')

def translate_with_apertium(text: str, target_lang: str) -> str:
    """Translate text using Apertium API. Raises on failure."""
    import json

    source_3letter = get_apertium_lang_code('en')
    target_3letter = get_apertium_lang_code(target_lang)
    langpair = f"{source_3letter}|{target_3letter}"

    url = CONFIG['apertium_endpoint']

    response = apertium_session.get(url, params={
        'langpair': langpair,
        'q': text
    }, timeout=30)
    response.raise_for_status()

    # Parse JSON response
    data = json.loads(response.text)
    if data.get('responseStatus') == 200:
        translated = data.get('responseData', {}).get('translatedText', text)
        if isinstance(translated, list):
            # Keep the first translation when several are returned
            translated = translated[0] if translated else text
        # Clean up the result
        return translated.strip()
    raise ValueError(f"Apertium API error: {data.get('message', 'Unknown error')}")

def mistral_system_prompt(target_lang: str) -> str:
    """Build the Mistral system prompt, including optional instruction,
    glossary and few-shot example files loaded by configure()"""
    prompt = (
        "You are a professional software localization translator.\n"
        f"Translate the text from English to {target_lang}.\n"
        "Rules:\n"
        "- Preserve all placeholders exactly as they are ({name}, {0}, %1, %s, %(name)s, %.2f, etc.). Do not translate or alter them.\n"
        "- Do not add explanations or quotes. Reply with the translation only."
    )
    for key, title in (('mistral_extra', 'Additional instructions'),
                       ('mistral_glossary', 'Terminology (source = target)'),
                       ('mistral_examples', 'Examples of correct translations')):
        content = CONFIG.get(key, '')
        if content:
            prompt += f'\n\n{title}:\n{content}'
    return prompt

def translate_with_mistral(text: str, target_lang: str, context: Optional[str] = None) -> str:
    """Translate text using Mistral chat completions. Raises on failure."""
    user_content = text
    if context:
        user_content = f'Context: {context}\n\nText to translate: {text}'

    response = mistral_session.post(CONFIG['mistral_endpoint'], json={
        'model': CONFIG['mistral_model'],
        'temperature': 0.2,
        'messages': [
            {'role': 'system', 'content': mistral_system_prompt(target_lang)},
            {'role': 'user', 'content': user_content},
        ],
    }, timeout=60)
    response.raise_for_status()
    data = response.json()
    content = data['choices'][0]['message']['content']
    if isinstance(content, list):
        # Some models return the content as a list of text chunks
        content = ''.join(chunk.get('text', '') for chunk in content
                          if isinstance(chunk, dict))
    return content.strip()

# ======================
# ENTRY CONTEXT (PO/TS)
# ======================
# Context extracted from translation files, sent to LLM providers as extra
# information for translation and quality review.

def po_entry_context(entry) -> str:
    """Build context from PO translator/extracted comments and code references"""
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
    """Build context from the TS context name (UI section)"""
    context = message.find_parent('context')
    if context:
        name = context.find('name')
        if name and name.text:
            return f"UI section: {name.text}"
    return None

# ======================
# QUALITY REVIEW (Mistral as a judge)
# ======================
def judge_translation(source: str, translation: str, target_lang: str, context: Optional[str] = None) -> dict:
    """Ask Mistral to review a translation against its source.
    Returns {'status': 'ok'|'issue'|'error', 'issues': [descriptions]}.
    Placeholders and formatting are checked separately by find_placeholders()."""
    import requests
    import json

    system_prompt = (
        "You are a translation quality reviewer for software localization.\n"
        "Compare the source text and its translation and reply with JSON only, in this exact format:\n"
        '{"status": "ok" or "issue", "issues": ["description of each problem"]}.\n'
        "Check for: omitted or added content, wrong meaning, inconsistent terminology "
        "(if a glossary is provided), inappropriate register or tone, unnatural phrasing.\n"
        "Placeholders and formatting are checked separately: do not report them.\n"
        'If the translation is correct, reply: {"status": "ok", "issues": []}.'
    )
    user_content = f"Source: {source}\n\nTranslation ({target_lang}): {translation}"
    if context:
        user_content += f"\n\nContext: {context}"
    glossary = CONFIG.get('mistral_glossary', '')
    if glossary:
        user_content += f"\n\nTerminology (source = target):\n{glossary}"

    try:
        response = mistral_session.post(CONFIG['mistral_endpoint'], json={
            'model': CONFIG['mistral_model'],
            'temperature': 0,
            'response_format': {'type': 'json_object'},
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_content},
            ],
        }, timeout=60)
        response.raise_for_status()
        data = response.json()
        content = data['choices'][0]['message']['content']
        if isinstance(content, list):
            content = ''.join(chunk.get('text', '') for chunk in content
                              if isinstance(chunk, dict))
        verdict = json.loads(content)
        status = verdict.get('status')
        if status not in ('ok', 'issue'):
            raise ValueError(f'Unexpected status: {status}')
        return {'status': status, 'issues': verdict.get('issues') or []}
    except requests.exceptions.RequestException as e:
        return {'status': 'error', 'issues': [f'Mistral request error: {e}']}
    except (ValueError, KeyError, IndexError) as e:
        return {'status': 'error', 'issues': [f'Mistral response error: {e}']}
