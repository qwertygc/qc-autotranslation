# qc-autotranslation

Auto-translation of PO/TS files (DeepL, Argostranslate, LINDAT, Apertium, Mistral)
with placeholder preservation, an in-memory and on-disk translation cache,
retries with backoff, and a Mistral-based quality check.

## Installation

Core dependencies (lightweight, provider independent):

    pip install -r requirements.txt

Provider-specific dependencies are only needed for the providers you use:

- Argostranslate (offline, heavy: pulls in torch and possibly CUDA libraries):
  `pip install argostranslate`
  To avoid the CUDA build of torch (several GB), install the CPU build first,
  then Argostranslate:
  `pip install torch --index-url https://download.pytorch.org/whl/cpu`
  `pip install argostranslate`
- DeepL: `pip install deepl`

For Argostranslate, install the language models once:
`argospm install translate-en_<LANG>` https://www.argosopentech.com/argospm/index/

## Configuration

Edit `config.ini`: choose the provider (`argostranslate`, `deepl`, `lindat`,
`apertium`, or `mistral`) and fill in the API key if needed.
Translations are cached in `translation_cache.json` across runs
(see the `cache_file` setting).

## Usage

    python translate.py --lang fr
    python translate.py --all
    python translate_md.py --input en/*.md --lang pt
    python qa_check.py --lang fr

## Building the executable

    pip install pyinstaller
    pyinstaller --onefile --name translate --add-data "config.ini:." translate.py
