"""
Markdown translation script using Argostranslate
- Translates text content in .md files while preserving structure (headers, links, code blocks, etc.)
- Configuration via config.ini file (same as translate.py)
- Outputs files in language-specific directories (e.g., pt/file.md)
- Preserves frontmatter YAML and metadata
- Provider logic is shared in translation_common.py

USAGE:
1. pip install -r requirements.txt
2. For Argostranslate: run once `argospm install translate-en_<LANG>` https://www.argosopentech.com/argospm/index/
3. Configure config.ini with your provider (argostranslate recommended for offline use)
4. Run: python translate_md.py --input en/*.md --lang pt
"""

import argparse
import re
from pathlib import Path
from typing import List, Optional

import translation_common

# ======================
# CONFIGURATION
# ======================
parser = argparse.ArgumentParser(description='Translate Markdown files using configured provider')
parser.add_argument('--input', nargs='+', required=True, help='Input .md file(s) or pattern (e.g., en/*.md)')
parser.add_argument('--lang', required=True, help='Target language code (e.g., fr, es, pt)')
parser.add_argument('--output-dir', default=None, help='Output directory base (default: current directory)')
parser.add_argument('--config', default='config.ini', help='Path to configuration file (default: config.ini)')
parser.add_argument('--retranslate', action='store_true', help='Re-translate ALL text content')
args = parser.parse_args()

TARGET_LANG = args.lang
CONFIG_PATH = args.config
RETRANSLATE_ALL = args.retranslate
BASE_DIR = Path.cwd()

# Load configuration into the shared provider module
translation_common.configure(translation_common.load_config(CONFIG_PATH))

# ======================
# TRANSLATION
# =====================
def translate_text(text: str) -> str:
    """Translate text using the configured provider"""
    return translation_common.translate(text, TARGET_LANG)

# ======================
# MARKDOWN PROCESSING
# ======================

class MarkdownProcessor:
    """Process Markdown content line by line, preserving structure while translating text"""

    FENCE_RE = re.compile(r'^(\s*)(`{3,}|~{3,}).*$')
    TAB_RE = re.compile(r'^(\s*===\s+)"([^"]*)"\s*$')
    ADMONITION_RE = re.compile(r'^(\s*(?:!!!|\?\?\?)[+\-]?\s*)(\S+)(\s+"([^"]*)")?\s*$')
    HEADER_RE = re.compile(r'^(#{1,6}\s+)(.*)$')
    PREFIX_RE = re.compile(r'^(\s*)((?:[-*+]|\d+\.)\s+)+(.*)$')
    QUOTE_RE = re.compile(r'^(\s*(?:>\s*)+)(.*)$')
    IMAGE_RE = re.compile(r'!\[([^\]]*)\]\(([^)]*)\)')
    LINK_RE = re.compile(r'\[([^\]]*)\]\(([^)]*)\)')
    TOKEN_RE = re.compile(
        r'(?P<image>!\[[^\]]*\]\([^)]*\))'
        r'|(?P<link>\[[^\]]*\]\([^)]*\))'
        r'|(?P<code>`[^`\n]+`)'
        r'|(?P<html></?[^>]+>)'
        r'|(?P<attrs>\{\s*[.:][^}]*\})'
        r'|(?P<placeholder>\{[^{}\n]*\})'
        r'|(?P<icon>:[\w-]+:)'
        r'|(?P<url>https?://\S+)'
    )

    def process_file(self, input_path: Path, output_path: Path) -> int:
        """Process a single Markdown file and return count of translated segments"""
        with open(input_path, 'r', encoding='utf-8') as f:
            lines = f.read().split('\n')

        translated_count = 0
        in_frontmatter = lines and lines[0].strip() == '---'
        in_code_block = False
        code_fence = None

        result_lines = []
        for index, line in enumerate(lines):
            if in_frontmatter:
                result_lines.append(line)
                if index > 0 and line.strip() == '---':
                    in_frontmatter = False
                continue

            fence_match = self.FENCE_RE.match(line)
            if fence_match:
                fence = fence_match.group(2)
                if not in_code_block:
                    in_code_block = True
                    code_fence = fence[0] * 3
                elif fence.startswith(code_fence[0]):
                    in_code_block = False
                    code_fence = None
                result_lines.append(line)
                continue

            if in_code_block:
                result_lines.append(line)
                continue

            processed, count = self.process_line(line)
            translated_count += count
            result_lines.append(processed)

        translated_content = '\n'.join(result_lines)

        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(translated_content)

        return translated_count

    def process_line(self, line: str):
        """Translate a single Markdown line, returns (new_line, translated_count)"""
        if not line.strip():
            return line, 0

        indent_match = re.match(r'^(\s*)\S', line)
        indent = indent_match.group(1) if indent_match else ''
        body = line[len(indent):]

        stripped = body.strip()

        if stripped in ('---', '***', '___', '==='):
            return line, 0

        tab_match = self.TAB_RE.match(body)
        if tab_match:
            translated = self._single_line(translate_text(tab_match.group(2)))
            new_body = f'{tab_match.group(1)}"{translated}"'
            return indent + new_body, 0 if translated == tab_match.group(2) else 1

        admonition_match = self.ADMONITION_RE.match(body)
        if admonition_match:
            if admonition_match.group(4) is None:
                return line, 0
            original = admonition_match.group(4)
            translated = self._single_line(translate_text(original))
            new_body = f'{admonition_match.group(1)}{admonition_match.group(2)} "{translated}"'
            return indent + new_body, 0 if translated == original else 1

        header_match = self.HEADER_RE.match(body)
        if header_match:
            translated, count = self.translate_inline(header_match.group(2))
            return indent + header_match.group(1) + translated, count

        quote_match = self.QUOTE_RE.match(body)
        if quote_match:
            inner, count = self.process_line(indent + quote_match.group(2))
            return indent + quote_match.group(1) + inner.lstrip(), count

        prefix_match = self.PREFIX_RE.match(body)
        if prefix_match:
            translated, count = self.translate_inline(prefix_match.group(3))
            new_body = prefix_match.group(1) + prefix_match.group(2) + translated
            return indent + new_body, count

        translated, count = self.translate_inline(body)
        return indent + translated, count

    def translate_inline(self, text: str):
        """Translate inline text; URLs, code, images, HTML, mkdocs attributes and {placeholders} never reach the engine"""
        parts = []
        translated_count = 0
        last_pos = 0

        for match in self.TOKEN_RE.finditer(text):
            fragment = text[last_pos:match.start()]
            processed, count = self.translate_fragment(fragment)
            translated_count += count
            parts.append(processed)

            token = match.group(0)
            kind = match.lastgroup
            if kind in ('link', 'image'):
                parsed = self.IMAGE_RE.match(token) if kind == 'image' else self.LINK_RE.match(token)
                label, url = parsed.group(1), parsed.group(2)
                if label.strip():
                    translated_label, count = self.translate_inline(label)
                    translated_count += count
                    prefix = '!' if kind == 'image' else ''
                    token = f'{prefix}[{translated_label}]({url})'
            parts.append(token)
            last_pos = match.end()

        fragment = text[last_pos:]
        processed, count = self.translate_fragment(fragment)
        translated_count += count
        parts.append(processed)

        return ''.join(parts), translated_count

    def translate_fragment(self, fragment: str):
        """Translate a pure-text fragment, preserving leading and trailing whitespace"""
        if not fragment or not fragment.strip():
            return fragment, 0

        leading = fragment[:len(fragment) - len(fragment.lstrip())]
        trailing = fragment[len(fragment.rstrip()):]
        core = fragment.strip()

        translated = self._single_line(translate_text(core))
        if translated == core:
            return fragment, 0
        return leading + translated + trailing, 1

    @staticmethod
    def _single_line(text: str) -> str:
        return re.sub(r'\s*\n\s*', ' ', text).strip()

# ======================
# FILE PROCESSING
# ======================
def expand_file_patterns(patterns: List[str]) -> List[Path]:
    """Expand file patterns (like en/*.md) to actual file paths"""
    files = []
    for pattern in patterns:
        if '*' in pattern or '?' in pattern:
            matches = list(Path('.').glob(pattern))
            files.extend(matches)
        else:
            file_path = Path(pattern)
            if file_path.exists():
                files.append(file_path)
            else:
                print(f"Warning: File not found: {pattern}")
    return files

def get_output_path(input_file: Path, base_output_dir: Optional[Path] = None) -> Path:
    """Generate output path in language-specific directory structure"""
    if base_output_dir:
        lang_dir = base_output_dir / TARGET_LANG
    else:
        relative_path = input_file.parent.relative_to(BASE_DIR) if input_file.parent != BASE_DIR else Path('.')
        lang_dir = BASE_DIR / TARGET_LANG / relative_path

    lang_dir.mkdir(parents=True, exist_ok=True)
    return lang_dir / input_file.name

def process_files():
    """Process all input files"""
    input_files = expand_file_patterns(args.input)

    if not input_files:
        print("No input files found matching the specified patterns.")
        return

    base_output_dir = Path(args.output_dir) if args.output_dir else BASE_DIR

    if not translation_common.init_provider(TARGET_LANG):
        exit(1)
    processor = MarkdownProcessor()
    total_translated = 0

    for input_file in input_files:
        if input_file.suffix.lower() != '.md':
            print(f"Skipping non-Markdown file: {input_file}")
            continue

        output_path = get_output_path(input_file, base_output_dir)

        if output_path.exists() and not RETRANSLATE_ALL:
            print(f"  \u21B7 {output_path.name} already exists, skipping (use --retranslate to overwrite)")
            continue

        try:
            display_path = output_path.relative_to(BASE_DIR)
        except ValueError:
            display_path = output_path
        print(f"Processing: {input_file} -> {display_path}")

        try:
            count = processor.process_file(input_file, output_path)
            total_translated += count
            print(f"  Translated {count} segments")
        except Exception as e:
            print(f"  Error processing {input_file.name}: {e}")
            import traceback
            traceback.print_exc()

    print(f"\nDone! Translated {total_translated} segments across {len(input_files)} files.")
    print(f"Output directory: {base_output_dir / TARGET_LANG}")

if __name__ == "__main__":
    process_files()
